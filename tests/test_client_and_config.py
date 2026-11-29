"""Offline unit tests for security, config, credentials, and TripoClient HTTP behavior."""

from __future__ import annotations

import email.message
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

from tripo_studio_mcp.client import TripoApiError, TripoClient
from tripo_studio_mcp.config import AppConfig
from tripo_studio_mcp.protocol import ToolError
from tripo_studio_mcp.security import (
    download_https_file,
    redact_secrets,
    safe_filename_stem,
    validate_https_url,
)

_PUBLIC_DNS = [(2, 1, 6, "", ("93.184.216.34", 443))]


class _FakeResponse:
    def __init__(self, body: bytes, status: int = 200, headers: dict[str, str] | None = None) -> None:
        self._buf = io.BytesIO(body)
        self.status = status
        msg = email.message.Message()
        for k, v in (headers or {}).items():
            msg[k] = v
        self.headers = msg

    def read(self, amt: int = -1) -> bytes:
        return self._buf.read(amt)

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        self._buf.close()


class _FakeOpener:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.requests: list = []

    def open(self, req, timeout=None):  # noqa: ARG002
        self.requests.append(req)
        return self._handler(req)


def _make_http_error(url: str, code: int, body: bytes = b"", headers: dict[str, str] | None = None):
    msg = email.message.Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    return urllib.error.HTTPError(url, code, f"HTTP {code}", msg, io.BytesIO(body))


class TestSecurityHelpers(unittest.TestCase):
    def test_safe_filename_stem(self) -> None:
        self.assertEqual(safe_filename_stem("../../etc/passwd"), "etc_passwd")
        self.assertEqual(safe_filename_stem("a\\b\x00c..d"), "a_bc_d")
        self.assertEqual(safe_filename_stem("CON"), "_CON")
        self.assertEqual(safe_filename_stem("..."), "asset")
        self.assertLessEqual(len(safe_filename_stem("a" * 200)), 120)

    def test_validate_https_url_blocks_ssrf_and_invalid(self) -> None:
        blocked = [
            "",
            "http://example.com/a",
            "https://user:pass@example.com/a",
            "https://example.com:8443/a",
            "https://127.0.0.1/secret",
            "https://10.0.0.1/internal",
            "https://169.254.169.254/latest/meta-data/",
            "https://[::1]/local",
            "https://[::ffff:127.0.0.1]/mapped",
            "https://224.0.0.1/multicast",
            "https://0.0.0.0/unspec",
            "https://example.com/has space",
        ]
        for bad in blocked:
            with self.assertRaises(ToolError, msg=f"Should block {bad!r}"):
                validate_https_url(bad)

        # DNS resolving to private IP must be blocked
        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("192.168.1.5", 443))]):
            with self.assertRaises(ToolError):
                validate_https_url("https://internal.example.test/file.glb")

        # Public DNS allowed
        with patch("socket.getaddrinfo", return_value=_PUBLIC_DNS):
            self.assertEqual(
                validate_https_url("https://cdn.example.com/model.glb"),
                "https://cdn.example.com/model.glb",
            )

    def test_download_https_file_redirects_cap_and_atomic_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "model.glb"

            # Valid 1-hop redirect with NO Authorization header
            def _handler(req):
                self.assertNotIn("Authorization", req.headers)
                if req.full_url.endswith("/start"):
                    raise _make_http_error(
                        req.full_url, 302, headers={"Location": "https://cdn.example.com/final.glb"}
                    )
                return _FakeResponse(b"GLB_DATA_OK", headers={"Content-Length": "11"})

            opener = _FakeOpener(_handler)
            with (
                patch("socket.getaddrinfo", return_value=_PUBLIC_DNS),
                patch("urllib.request.build_opener", return_value=opener),
            ):
                saved = download_https_file("https://cdn.example.com/start", dest, max_bytes=1024)
            self.assertEqual(saved.read_bytes(), b"GLB_DATA_OK")
            self.assertEqual(len(opener.requests), 2)

            # Redirect to metadata IP must be blocked
            def _ssrf_redir(req):
                raise _make_http_error(
                    req.full_url, 302, headers={"Location": "https://169.254.169.254/latest/meta-data/"}
                )

            with (
                patch("socket.getaddrinfo", return_value=_PUBLIC_DNS),
                patch("urllib.request.build_opener", return_value=_FakeOpener(_ssrf_redir)),
            ):
                with self.assertRaises(ToolError):
                    download_https_file("https://cdn.example.com/start", Path(tmp) / "bad.glb")

            # Byte cap enforced and .tmp file cleaned up
            def _big_stream(_req):
                return _FakeResponse(b"X" * 50)

            cap_dest = Path(tmp) / "capped.glb"
            with (
                patch("socket.getaddrinfo", return_value=_PUBLIC_DNS),
                patch("urllib.request.build_opener", return_value=_FakeOpener(_big_stream)),
            ):
                with self.assertRaises(ToolError):
                    download_https_file("https://cdn.example.com/big", cap_dest, max_bytes=10)
            self.assertFalse(cap_dest.exists())
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])

    def test_redact_secrets(self) -> None:
        raw = "Failed with Authorization: Bearer tsk_supersecret12345 and key my_custom_token_99"
        masked = redact_secrets(raw, ["my_custom_token_99"])
        self.assertNotIn("tsk_supersecret12345", masked)
        self.assertNotIn("my_custom_token_99", masked)
        self.assertIn("[REDACTED]", masked)


class TestConfigAndCredentials(unittest.TestCase):
    def test_regions_and_base_url_override(self) -> None:
        cfg_ov = AppConfig.from_env({})
        self.assertEqual(cfg_ov.base_url, "https://openapi.tripo3d.ai")

        cfg_cn = AppConfig.from_env({"TRIPO_REGION": "cn"})
        self.assertEqual(cfg_cn.base_url, "https://openapi.tripo3d.com")

        with patch("socket.getaddrinfo", return_value=_PUBLIC_DNS):
            cfg_custom = AppConfig.from_env({"TRIPO_BASE_URL": "https://proxy.example.com/"})
        self.assertEqual(cfg_custom.base_url, "https://proxy.example.com")

        with self.assertRaises(ToolError):
            AppConfig.from_env({"TRIPO_BASE_URL": "http://insecure.example.com"})
        with self.assertRaises(ToolError):
            AppConfig.from_env({"TRIPO_BASE_URL": "https://127.0.0.1"})

    def test_keychain_only_ignores_env_key(self) -> None:
        cfg = AppConfig.from_env(
            {
                "TRIPO_API_KEY": "tsk_env_should_be_ignored",
                "TRIPO_KEYCHAIN_ONLY": "1",
                "TRIPO_KEYCHAIN_SERVICE": "tripo-api-key",
            }
        )
        self.assertIsNone(cfg.api_key_env)
        with patch("tripo_studio_mcp.config._read_macos_keychain", return_value="tsk_from_keychain") as mock_kc:
            self.assertEqual(cfg.resolve_api_key(), "tsk_from_keychain")
            mock_kc.assert_called_once_with("tripo-api-key", None)

        with patch("tripo_studio_mcp.config._read_macos_keychain", return_value=None):
            with self.assertRaises(ToolError):
                cfg.resolve_api_key()


class TestTripoClient(unittest.TestCase):
    def _make_config(self) -> AppConfig:
        return AppConfig.from_env({"TRIPO_API_KEY": "tsk_secret_test_key_999"})

    def test_429_retries_only_on_idempotent_reads(self) -> None:
        sleeps: list[float] = []
        calls = {"count": 0}

        def _handler(req):
            calls["count"] += 1
            self.assertEqual(req.get_header("Authorization"), "Bearer tsk_secret_test_key_999")
            if calls["count"] == 1:
                raise _make_http_error(req.full_url, 429, headers={"Retry-After": "2"})
            if calls["count"] == 2:
                raise _make_http_error(req.full_url, 429, headers={"X-RateLimit-Reset": "1005"})
            return _FakeResponse(json.dumps({"code": 0, "data": {"balance": 420}}).encode())

        client = TripoClient(
            self._make_config(),
            opener=_FakeOpener(_handler),
            sleep_fn=sleeps.append,
            time_fn=lambda: 1000.0,
        )
        data = client.get_balance()
        self.assertEqual(data, {"balance": 420})
        self.assertEqual(sleeps, [2.0, 5.0])

        # Paid/mutating POST must NEVER retry on 429
        paid_sleeps: list[float] = []
        paid_calls = {"count": 0}

        def _paid_429(req):
            paid_calls["count"] += 1
            raise _make_http_error(
                req.full_url,
                429,
                body=json.dumps({"code": 2000, "message": "Rate limited"}).encode(),
                headers={"Retry-After": "1"},
            )

        paid_client = TripoClient(
            self._make_config(),
            opener=_FakeOpener(_paid_429),
            sleep_fn=paid_sleeps.append,
        )
        with self.assertRaises(TripoApiError):
            paid_client.post_operation("/v3/generation/text-to-model", {"prompt": "cat"})
        self.assertEqual(paid_calls["count"], 1)
        self.assertEqual(paid_sleeps, [])

    def test_authenticated_redirect_blocked_and_errors_redacted(self) -> None:
        def _redir(req):
            raise _make_http_error(req.full_url, 302, headers={"Location": "https://evil.example.com"})

        client = TripoClient(self._make_config(), opener=_FakeOpener(_redir))
        with self.assertRaises(ToolError) as ctx:
            client.get_balance()
        self.assertIn("Blocked HTTP 302 redirect", str(ctx.exception))

        # Envelope error with suggestion, request_id, and secret redaction
        def _api_err(_req):
            payload = {
                "code": 1004,
                "message": "Invalid token tsk_secret_test_key_999",
                "suggestion": "Check key",
                "request_id": "req-abc",
            }
            return _FakeResponse(json.dumps(payload).encode(), status=200)

        err_client = TripoClient(self._make_config(), opener=_FakeOpener(_api_err))
        with self.assertRaises(TripoApiError) as err_ctx:
            err_client.get_usage()
        msg = str(err_ctx.exception)
        self.assertNotIn("tsk_secret_test_key_999", msg)
        self.assertIn("Suggestion: Check key", msg)
        self.assertIn("request_id=req-abc", msg)

    def test_presigned_upload_never_sends_authorization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gltf = Path(tmp) / "scene.gltf"
            gltf.write_text('{"asset":{"version":"2.0"}}', encoding="utf-8")

            opener = _FakeOpener(
                lambda req: (
                    _FakeResponse(
                        json.dumps(
                            {
                                "code": 0,
                                "data": {
                                    "presigned_url": "https://storage.example.com/upload/123",
                                    "file_token": "tok-presigned-1",
                                },
                            }
                        ).encode()
                    )
                    if req.full_url.endswith("/v3/files/presign")
                    else _FakeResponse(b"", status=200)
                )
            )
            client = TripoClient(self._make_config(), opener=opener)
            with patch("socket.getaddrinfo", return_value=_PUBLIC_DNS):
                result = client.upload_model(str(gltf))

            self.assertEqual(result["file_token"], "tok-presigned-1")
            self.assertEqual(result["upload_method"], "presigned_put")
            self.assertEqual(len(opener.requests), 2)

            presign_req, put_req = opener.requests
            self.assertEqual(presign_req.get_header("Authorization"), "Bearer tsk_secret_test_key_999")
            self.assertEqual(put_req.get_method(), "PUT")
            self.assertEqual(put_req.get_header("Content-type"), "application/octet-stream")
            self.assertIsNone(put_req.get_header("Authorization"))
            self.assertNotIn("Authorization", put_req.headers)

    def test_direct_multipart_upload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "ref.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\nFAKE")

            opener = _FakeOpener(
                lambda _req: _FakeResponse(json.dumps({"code": 0, "data": {"file_token": "tok-img-1"}}).encode())
            )
            client = TripoClient(self._make_config(), opener=opener)
            result = client.upload_image(str(img))
            self.assertEqual(result["file_token"], "tok-img-1")
            self.assertEqual(result["upload_method"], "multipart")
            req = opener.requests[0]
            self.assertTrue(req.full_url.endswith("/v3/files"))
            self.assertIn("multipart/form-data; boundary=", req.get_header("Content-type"))
            self.assertIn(b'name="file"', req.data)


if __name__ == "__main__":
    unittest.main()
