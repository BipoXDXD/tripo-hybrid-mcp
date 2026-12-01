"""Offline transfer integration tests; no API key, OAuth request, or live network."""

from __future__ import annotations

import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

from tripo_studio_mcp.config import AppConfig
from tripo_studio_mcp.protocol import ToolError, ToolInputError
from tripo_studio_mcp.studio_transfer import build_transfer_tool

_PUBLIC_DNS = [(2, 1, 6, "", ("93.184.216.34", 443))]
_SIGNED_URL = "https://upload.example.test/asset?X-Amz-Signature=never-log-this"


class _Api:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.task = {"task_id": "api-1", "status": "success", "output": {"model_url": "https://cdn.example.test/file.glb?signature=source-secret"}}

    def get_task(self, task_id):
        self.calls.append(task_id)
        return copy.deepcopy(self.task)


class _Studio:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.grant = {"object_key": "personal/upload/object-1", "upload_url": _SIGNED_URL,
                      "required_headers": {"x-amz-meta-test": "required-value"}, "expire_time": "2026-12-01T23:00:00Z"}
        self.import_error = False
        self.text_content = False
        self.remote = {"task": {"task_id": "studio-1", "status": "submit", "task_type": "import_model", "model_ids": None,
                                "model_family": "creation", "model_version": "auto"},
                       "operation": "import_model", "idempotency_key": "intent-1"}

    def call_tool(self, name, args):
        self.calls.append((name, dict(args)))
        if name.endswith("upload_grant"):
            value = {"upload_grant": copy.deepcopy(self.grant)}
        elif name == "tripo_import_model":
            if self.import_error:
                raise RuntimeError("Bearer oauth-secret " + _SIGNED_URL)
            value = copy.deepcopy(self.remote)
        else:
            raise AssertionError("Unexpected Studio call: " + name)
        if self.text_content:
            return {"content": [{"type": "text", "text": json.dumps(value)}]}
        return {"structuredContent": value}


class _Response:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None


class _Opener:
    def __init__(self) -> None:
        self.requests = []
        self.error = None

    def open(self, request, timeout=None):
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return _Response()


class TestStudioTransfer(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config = AppConfig(state_dir=self.root / "state", output_dir=self.root / "outputs", api_key_env="tsk_api-secret")
        self.api = _Api()
        self.studio = _Studio()
        self.opener = _Opener()
        self.tool = build_transfer_tool(self.api, self.studio, self.config)
        self.model = self.root / "model.glb"
        self.model.write_bytes(b"glTFmodel-body")
        self.image = self.root / "image.png"
        self.image.write_bytes(b"\x89PNG\r\n\x1a\nimage-body")
        self.dns = patch("socket.getaddrinfo", return_value=_PUBLIC_DNS)
        self.dns.start()
        self.openers = patch("tripo_studio_mcp.studio_transfer.urllib.request.build_opener", return_value=self.opener)
        self.build_opener = self.openers.start()

    def tearDown(self) -> None:
        self.openers.stop()
        self.dns.stop()
        self.temp.cleanup()

    def _model_args(self, **updates):
        return {"kind": "model", "file_path": str(self.model), "approved_write": True, "idempotency_key": "intent-1", **updates}

    def _download(self, url, destination, **kwargs):
        self.assertEqual(kwargs["max_bytes"], 100 * 1024 * 1024)
        Path(destination).write_bytes(b"glTFdownloaded-model")
        return destination

    def test_dry_run_has_no_network_dns_file_reads_or_writes(self) -> None:
        with patch("socket.getaddrinfo", side_effect=AssertionError("DNS in dry run")), \
             patch.object(Path, "open", side_effect=AssertionError("file read in dry run")), \
             patch("tripo_studio_mcp.studio_transfer.download_https_file", side_effect=AssertionError("download in dry run")):
            api_result = self.tool.handler({"kind": "model", "api_task_id": "api-1"})
            local_result = self.tool.handler({"kind": "image", "file_path": str(self.image)})
        self.assertTrue(api_result["dry_run"])
        self.assertEqual(local_result["size_bytes"], self.image.stat().st_size)
        self.assertEqual(api_result["cost_reference"]["credits"], 0)
        self.assertEqual(api_result["billing_source"], "studio_subscription")
        self.assertFalse(self.config.state_dir.exists())
        self.assertEqual(self.api.calls, [])
        self.assertEqual(self.studio.calls, [])
        self.build_opener.assert_not_called()

    def test_exactly_one_source_and_input_types(self) -> None:
        invalid = [
            {"kind": "model"},
            {"kind": "model", "file_path": str(self.model), "api_task_id": "api-1"},
            {"kind": "other", "api_task_id": "api-1"},
            {"kind": [], "api_task_id": "api-1"},
            {"kind": "image", "api_task_id": "https://bad.test/"},
            {"kind": "image", "api_task_id": "api-1", "approved_write": "true"},
            {"kind": "image", "api_task_id": "api-1", "unexpected": True},
            {"kind": "model", "file_path": str(self.model), "output_key": "model_url"},
        ]
        for args in invalid:
            with self.subTest(args=args), self.assertRaises(ToolInputError):
                self.tool.handler(args)
        self.assertEqual(self.studio.calls, [])

    def test_approved_model_requires_explicit_stable_key_before_network(self) -> None:
        with self.assertRaises(ToolInputError):
            self.tool.handler({"kind": "model", "api_task_id": "api-1", "approved_write": True})
        self.assertEqual(self.api.calls, [])

    def test_image_upload_returns_key_without_image_task_or_import(self) -> None:
        result = self.tool.handler({"kind": "image", "file_path": str(self.image), "approved_write": True})
        self.assertEqual(self.studio.calls, [("tripo_create_image_upload_grant", {"size_bytes": self.image.stat().st_size, "content_type": "image/png"})])
        self.assertEqual(result["image_key"], self.studio.grant["object_key"])
        self.assertEqual(result["resource_key"], result["image_key"])
        self.assertFalse(result["image_asset_created"])
        request = self.opener.requests[0]
        self.assertEqual(request.method, "PUT")
        self.assertEqual(request.data, self.image.read_bytes())
        self.assertEqual(request.get_header("Content-type"), "image/png")
        self.assertEqual(request.get_header("Content-length"), str(len(request.data)))
        self.assertEqual(request.get_header("X-amz-meta-test"), "required-value")
        self.assertIsNone(request.get_header("Authorization"))
        self.assertIsNone(request.get_header("Cookie"))

    def test_model_upload_exact_grant_then_import_returns_pending_task(self) -> None:
        result = self.tool.handler(self._model_args())
        self.assertEqual(self.studio.calls, [
            ("tripo_create_model_upload_grant", {"size_bytes": self.model.stat().st_size, "format": "glb"}),
            ("tripo_import_model", {"idempotency_key": "intent-1", "resource_key": self.studio.grant["object_key"]}),
        ])
        self.assertEqual(result["task_id"], "studio-1")
        self.assertEqual(result["task"]["status"], "submit")
        self.assertEqual(result["remote_result"], self.studio.remote)
        self.assertTrue(result["import_submitted"])
        self.assertEqual(self.opener.requests[0].get_header("Content-type"), "application/octet-stream")

    def test_completed_model_replay_does_not_upload_or_import_again(self) -> None:
        first = self.tool.handler(self._model_args())
        second = build_transfer_tool(self.api, self.studio, self.config).handler(self._model_args())
        self.assertTrue(second["replayed"])
        self.assertEqual(first["task_id"], second["task_id"])
        self.assertEqual(len(self.studio.calls), 2)
        self.assertEqual(len(self.opener.requests), 1)

    def test_same_key_different_source_is_rejected(self) -> None:
        self.tool.handler(self._model_args())
        other = self.root / "other.glb"
        other.write_bytes(b"glTFother")
        with self.assertRaises(ToolInputError):
            self.tool.handler(self._model_args(file_path=str(other)))
        self.assertEqual(len(self.studio.calls), 2)

    def test_mcp_text_json_fallback(self) -> None:
        self.studio.text_content = True
        self.assertEqual(self.tool.handler(self._model_args())["task_id"], "studio-1")

    def test_api_source_downloads_existing_output_and_deletes_temp_file(self) -> None:
        with patch("tripo_studio_mcp.studio_transfer.download_https_file", side_effect=self._download) as download:
            result = self.tool.handler({"kind": "model", "api_task_id": "api-1", "approved_write": True, "idempotency_key": "intent-api"})
        self.assertEqual(self.api.calls, ["api-1"])
        self.assertEqual(download.call_count, 1)
        self.assertEqual(result["task_id"], "studio-1")
        self.assertEqual(list((self.config.state_dir / "studio_transfers").glob("download-*")), [])

    def test_api_must_be_successful_matching_owned_task(self) -> None:
        for update in [{"status": "running"}, {"status": "fail"}, {"task_id": "another-owner"}, {"output": None}]:
            with self.subTest(update=update):
                original = copy.deepcopy(self.api.task)
                self.api.task.update(update)
                with self.assertRaises(ToolError):
                    self.tool.handler({"kind": "model", "api_task_id": "api-1", "approved_write": True, "idempotency_key": "intent-api"})
                self.api.task = original
        self.assertEqual(self.studio.calls, [])
        self.assertEqual(self.opener.requests, [])

    def test_rejects_kind_mismatch_and_preview_substrings(self) -> None:
        outputs = [
            {"model_url": "https://cdn.example.test/not-a-model.png"},
            {"pbr_model_image": "https://cdn.example.test/model.glb"},
            {"rendered_image_url": "https://cdn.example.test/preview.png"},
        ]
        for index, output in enumerate(outputs):
            self.api.task["output"] = output
            with self.assertRaises(ToolError):
                self.tool.handler({"kind": "image" if index == 2 else "model", "api_task_id": "api-1", "approved_write": True, "idempotency_key": "intent-api"})
        self.assertEqual(self.studio.calls, [])

    def test_generated_image_output_is_eligible(self) -> None:
        self.api.task["output"] = {"generated_image_url": "https://cdn.example.test/image.webp?source=secret"}

        def download(_url, path, **kwargs):
            self.assertEqual(kwargs["max_bytes"], 20 * 1024 * 1024)
            path.write_bytes(b"RIFFimageWEBP")

        with patch("tripo_studio_mcp.studio_transfer.download_https_file", side_effect=download):
            self.tool.handler({"kind": "image", "api_task_id": "api-1", "approved_write": True})
        self.assertEqual(self.studio.calls[0][1]["content_type"], "image/webp")

    def test_multiple_outputs_require_exact_selection(self) -> None:
        self.api.task["output"]["pbr_model"] = "https://cdn.example.test/second.glb"
        args = {"kind": "model", "api_task_id": "api-1", "approved_write": True, "idempotency_key": "intent-api"}
        with self.assertRaises(ToolInputError):
            self.tool.handler(args)
        self.assertEqual(self.studio.calls, [])
        with patch("tripo_studio_mcp.studio_transfer.download_https_file", side_effect=self._download) as download:
            self.tool.handler({**args, "output_key": "pbr_model"})
        self.assertEqual(download.call_args.args[0], "https://cdn.example.test/second.glb")

    def test_api_private_output_rejected_before_download_or_upload(self) -> None:
        self.api.task["output"]["model_url"] = "https://127.0.0.1/model.glb?secret=not-for-logs"
        with patch("tripo_studio_mcp.studio_transfer.download_https_file") as download:
            with self.assertRaises(ToolError) as error:
                self.tool.handler({"kind": "model", "api_task_id": "api-1", "approved_write": True, "idempotency_key": "intent-api"})
        self.assertNotIn("not-for-logs", str(error.exception))
        download.assert_not_called()
        self.assertEqual(self.studio.calls, [])

    def test_file_limits_and_extensions_are_validated_before_grant(self) -> None:
        for filename, kind, size in [("zero.glb", "model", 0), ("bad.gltf", "model", 1), ("big.glb", "model", 100 * 1024 * 1024 + 1), ("big.png", "image", 20 * 1024 * 1024 + 1)]:
            path = self.root / filename
            with path.open("wb") as stream:
                stream.truncate(size)
            with self.subTest(filename=filename), self.assertRaises(ToolInputError):
                self.tool.handler({"kind": kind, "file_path": str(path), "approved_write": True, "idempotency_key": "intent-limits"})
        self.assertEqual(self.studio.calls, [])

    def test_rejects_grant_auth_cookie_header_conflicts_and_private_urls(self) -> None:
        invalid = [
            {"required_headers": {"Authorization": "Bearer oauth-secret"}},
            {"required_headers": {"Cookie": "secret=cookie"}},
            {"required_headers": {"Content-Type": "text/plain"}},
            {"required_headers": {"Content-Length": "99999"}},
            {"required_headers": {"x-amz-meta-test": "value\r\nAuthorization: secret"}},
            {"required_headers": {"X-Test": "not-allowed"}},
            {"upload_url": "http://upload.example.test/unsafe"},
            {"upload_url": "https://192.168.1.1/private?secret=danger"},
        ]
        for index, update in enumerate(invalid):
            with self.subTest(update=update):
                original = copy.deepcopy(self.studio.grant)
                self.studio.grant.update(update)
                with self.assertRaises(ToolError) as error:
                    self.tool.handler(self._model_args(idempotency_key=f"invalid-{index}"))
                self.assertNotIn("oauth-secret", str(error.exception))
                self.assertNotIn("never-log-this", str(error.exception))
                self.studio.grant = original
        self.assertEqual(self.opener.requests, [])

    def test_signed_upload_redirect_rejected_without_retry(self) -> None:
        self.opener.error = urllib.error.HTTPError(_SIGNED_URL, 307, "redirect " + _SIGNED_URL, {"Location": "https://other.test/"}, io.BytesIO())
        with self.assertRaises(ToolError) as error:
            self.tool.handler(self._model_args())
        self.assertIn("upload_started", str(error.exception))
        self.assertNotIn("never-log-this", str(error.exception))
        self.assertEqual(len(self.opener.requests), 1)
        self.assertEqual(len(self.studio.calls), 1)
        with self.assertRaises(ToolError):
            self.tool.handler(self._model_args())
        self.assertEqual(len(self.opener.requests), 1)
        self.assertEqual(len(self.studio.calls), 1)

    def test_grant_if_none_match_star_is_forwarded_exactly(self) -> None:
        self.studio.grant["required_headers"]["If-None-Match"] = "*"
        self.tool.handler(self._model_args())
        self.assertEqual(self.opener.requests[0].get_header("If-none-match"), "*")

    def test_grant_if_none_match_other_values_rejected_before_put(self) -> None:
        for index, value in enumerate(['"etag"', " *", "*,other", ""]):
            with self.subTest(value=value):
                self.studio.grant["required_headers"]["If-None-Match"] = value
                with self.assertRaises(ToolError) as error:
                    self.tool.handler(self._model_args(idempotency_key=f"if-none-match-invalid-{index}"))
                self.assertIn("grant_received", str(error.exception))
        self.assertEqual(self.opener.requests, [])

    def test_import_unknown_recovers_same_key_without_second_upload(self) -> None:
        self.studio.import_error = True
        with self.assertRaises(ToolError) as error:
            self.tool.handler(self._model_args())
        self.assertIn("import_unknown", str(error.exception))
        self.assertIn(self.studio.grant["object_key"], str(error.exception))
        self.assertNotIn("oauth-secret", str(error.exception))
        self.assertNotIn("never-log-this", str(error.exception))
        self.studio.import_error = False
        result = build_transfer_tool(self.api, self.studio, self.config).handler(self._model_args())
        self.assertEqual(result["task_id"], "studio-1")
        self.assertEqual(len(self.opener.requests), 1)
        self.assertEqual([name for name, _ in self.studio.calls].count("tripo_create_model_upload_grant"), 1)
        self.assertEqual([args for name, args in self.studio.calls if name == "tripo_import_model"], [
            {"resource_key": self.studio.grant["object_key"], "idempotency_key": "intent-1"},
            {"resource_key": self.studio.grant["object_key"], "idempotency_key": "intent-1"},
        ])

    def test_records_and_return_values_do_not_contain_access_urls(self) -> None:
        self.studio.remote["task"]["download_url"] = "https://cdn.test/private?signature=remote-secret"
        self.studio.remote["access_token"] = "oauth-secret"
        result = self.tool.handler(self._model_args())
        record_text = "".join(path.read_text() for path in self.config.state_dir.rglob("*.json"))
        rendered = json.dumps(result) + record_text
        for value in ["never-log-this", "oauth-secret", "tsk_api-secret", "remote-secret"]:
            self.assertNotIn(value, rendered)
        self.assertNotIn("https://", rendered)
        self.assertEqual(result["task"]["task_id"], "studio-1")

    def test_malformed_remote_task_id_is_not_rendered_or_saved(self) -> None:
        self.studio.remote["task"]["task_id"] = "https://cdn.test/private?signature=remote-secret"
        with self.assertRaises(ToolError) as error:
            self.tool.handler(self._model_args())
        rendered = str(error.exception) + "".join(path.read_text() for path in self.config.state_dir.rglob("*.json"))
        self.assertNotIn("remote-secret", rendered)
        self.assertIn("import_unknown", rendered)


if __name__ == "__main__":
    unittest.main()
