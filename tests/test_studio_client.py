"""Official SDK integration tested entirely with an in-memory HTTP transport."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
from pathlib import Path
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from tripo_studio_mcp.studio_auth import StudioAuthError, StudioConfig, StudioError
from tripo_studio_mcp.studio_client import StudioClient

_HAS_SDK = importlib.util.find_spec("mcp") is not None


class MemoryStore:
    def __init__(self, record=None):
        self.record = {} if record is None else record
        self.saves = 0

    def load(self):
        return dict(self.record)

    def save(self, record):
        self.record = dict(record)
        self.saves += 1


class TestStudioLazyConstruction(unittest.TestCase):
    def test_construction_does_not_read_configuration_credentials_or_sdk(self):
        with (
            patch("tripo_studio_mcp.studio_client.credential_store", side_effect=AssertionError("credential read")),
            patch.object(StudioConfig, "from_env", side_effect=AssertionError("environment read")),
            patch("tripo_studio_mcp.studio_client.require_sdk", side_effect=AssertionError("SDK imported")),
        ):
            StudioClient()

    def test_status_distinguishes_credentials_from_verified_authentication(self):
        config = StudioConfig(Path("work/studio-test"))
        secret = "sensitive-access-token"
        with patch("tripo_studio_mcp.studio_client.credential_store", return_value=MemoryStore({"tokens": {"access_token": secret}})):
            result = StudioClient(config).status()
        self.assertTrue(result["credentials_present"])
        self.assertFalse(result["authentication_verified"])
        self.assertNotIn(secret, json.dumps(result))


@unittest.skipUnless(_HAS_SDK, "Optional hybrid SDK is not installed")
class TestStudioSDKTransport(unittest.TestCase):
    def setUp(self):
        import httpx2

        self.httpx = httpx2
        self.requests = []
        self.tool_status = 200
        self.tool_error = False
        self.tool_result = None
        self.pages = False
        self.oauth_login = False
        self.issuer_support = False
        self.store = MemoryStore({"tokens": {"access_token": "studio-secret", "refresh_token": "studio-refresh"}})
        self.config = StudioConfig(Path("work/studio-test"), timeout_s=2)
        self.client = StudioClient(self.config)
        self.real_client = httpx2.AsyncClient
        transport = httpx2.MockTransport(self.handle)

        def factory(**kwargs):
            self.assertFalse(kwargs["trust_env"])
            self.assertFalse(kwargs["follow_redirects"])
            return self.real_client(transport=transport, **kwargs)

        self.patch_client = patch("httpx2.AsyncClient", side_effect=factory)
        self.patch_store = patch("tripo_studio_mcp.studio_client.credential_store", return_value=self.store)
        self.patch_browser = patch("tripo_studio_mcp.studio_auth.webbrowser.open", side_effect=AssertionError("unexpected browser"))
        self.patch_client.start()
        self.patch_store.start()
        self.patch_browser.start()
        self.addCleanup(self.patch_client.stop)
        self.addCleanup(self.patch_store.stop)
        self.addCleanup(self.patch_browser.stop)

    def handle(self, request):
        # Decode every JSON POST so redirected tool submissions remain visible
        # to calls(), including the trailing-slash target /mcp/.
        data = None
        if request.method == "POST":
            try:
                decoded = json.loads(request.content)
                data = decoded if isinstance(decoded, dict) else None
            except (ValueError, UnicodeError):
                pass  # OAuth token requests are form-encoded.
        self.requests.append((request, data))
        if self.oauth_login and request.url.path == "/.well-known/oauth-protected-resource":
            return self.httpx.Response(200, json={
                "resource": "https://msapi.tripo3d.ai/mcp",
                "authorization_servers": ["https://msapi.tripo3d.ai"],
            })
        if self.oauth_login and request.url.path == "/.well-known/oauth-authorization-server":
            return self.httpx.Response(200, json={
                "issuer": "https://msapi.tripo3d.ai",
                "authorization_endpoint": "https://msapi.tripo3d.ai/oauth/authorize",
                "token_endpoint": "https://msapi.tripo3d.ai/oauth/token",
                "response_types_supported": ["code"],
                "code_challenge_methods_supported": ["S256"],
                "authorization_response_iss_parameter_supported": self.issuer_support,
            })
        if request.url.path == "/oauth/token":
            if self.oauth_login:
                values = parse_qs(request.content.decode())
                self.assertEqual(values["grant_type"], ["authorization_code"])
                self.assertEqual(values["client_id"], ["studio-codex"])
                self.assertIn("code_verifier", values)
            else:
                self.assertIn(b"grant_type=refresh_token", request.content)
            self.assertNotIn(b"api-secret", request.content)
            return self.httpx.Response(200, json={"access_token": "renewed-secret", "refresh_token": "studio-refresh", "expires_in": 3600})
        if request.url.path != "/mcp":
            return self.httpx.Response(404)
        if request.method == "GET":
            return self.httpx.Response(405)
        if data is None:
            return self.httpx.Response(405)
        if self.oauth_login and not request.headers.get("authorization"):
            return self.httpx.Response(401, headers={
                "www-authenticate": 'Bearer resource_metadata="https://msapi.tripo3d.ai/.well-known/oauth-protected-resource"',
            })
        method = data.get("method")
        if method == "server/discover":
            return self.httpx.Response(200, json={"jsonrpc": "2.0", "id": data["id"], "error": {"code": -32601, "message": "Method not found"}})
        if method == "initialize":
            result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}}, "serverInfo": {"name": "offline-studio", "version": "1"}}
        elif method == "tools/list":
            cursor = data.get("params", {}).get("cursor")
            result = {"tools": [{"name": "tripo_text_to_model", "description": "test", "inputSchema": {"type": "object"}}]}
            if self.pages and not cursor:
                result["nextCursor"] = "page-2"
            elif cursor:
                result["tools"] = [{"name": "tripo_get_model_task", "inputSchema": {"type": "object"}}]
        elif method == "tools/call":
            if self.tool_status != 200:
                return self.httpx.Response(self.tool_status, headers={
                    "www-authenticate": "Bearer", "location": "https://msapi.tripo3d.ai/mcp/",
                })
            result = self.tool_result or {
                "content": [{"type": "text", "text": "recoverable failure" if self.tool_error else "accepted"}],
                "isError": self.tool_error,
                "structuredContent": {"task_id": "task-123", "recoverydata": {"idempotency_key": "intent-1"}},
            }
        elif method and method.startswith("notifications/"):
            return self.httpx.Response(202)
        else:
            return self.httpx.Response(400)
        return self.httpx.Response(200, json={"jsonrpc": "2.0", "id": data["id"], "result": result})

    def calls(self):
        return [(request, data) for request, data in self.requests if data and data.get("method") == "tools/call"]

    def test_raw_success_preserves_structured_recovery_and_api_credentials_are_unused(self):
        with patch.dict("os.environ", {"TRIPO_API_KEY": "api-secret"}):
            result = self.client.call_tool("tripo_text_to_model", {"prompt": "offline", "idempotency_key": "intent-1"})
        self.assertFalse(result["isError"])
        self.assertEqual(result["structuredContent"]["recoverydata"], {"idempotency_key": "intent-1"})
        self.assertEqual(len(self.calls()), 1)
        request, data = self.calls()[0]
        self.assertEqual(request.headers["authorization"], "Bearer studio-secret")
        self.assertEqual(data["params"]["arguments"]["idempotency_key"], "intent-1")
        self.assertNotIn("api-secret", str(request.headers))

    def test_server_tool_error_is_returned_intact_without_replay(self):
        self.tool_error = True
        result = self.client.call_tool("tripo_text_to_model", {})
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["task_id"], "task-123")
        self.assertEqual(len(self.calls()), 1)

    def test_http_401_and_500_never_retry_task_or_open_browser(self):
        for status in (401, 500, 307, 308):
            with self.subTest(status=status):
                self.requests.clear()
                self.tool_status = status
                with self.assertRaises(StudioError) as raised:
                    self.client.call_tool("tripo_text_to_model", {})
                self.assertNotIn("studio-secret", str(raised.exception))
                self.assertEqual(len(self.calls()), 1)
                self.assertFalse(any(
                    request.method == "POST" and request.url.path == "/mcp/"
                    for request, _ in self.requests
                ))
                self.assertFalse(any(request.url.path.startswith("/.well-known/") for request, _ in self.requests))

    async def fake_browser_redirect(self, _callback, url, *, wrong_state=False, wrong_issuer=False):
        values = parse_qs(urlsplit(url).query)
        self.assertEqual(values["client_id"], ["studio-codex"])
        self.assertEqual(values["code_challenge_method"], ["S256"])
        self.assertTrue(values["code_challenge"][0])
        redirect = urlsplit(values["redirect_uri"][0])
        self.assertEqual(redirect.hostname, "127.0.0.1")
        params = {
            "code": "offline-code",
            "state": "wrong-private-state" if wrong_state else values["state"][0],
            "iss": "https://unexpected.test" if wrong_issuer else "https://msapi.tripo3d.ai",
        }
        reader, writer = await asyncio.open_connection(redirect.hostname, redirect.port)
        writer.write(f"GET /callback?{urlencode(params)} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode())
        await writer.drain()
        await reader.read()
        writer.close()
        await writer.wait_closed()

    def test_explicit_login_uses_sdk_pkce_and_persists_only_verified_credentials(self):
        self.oauth_login = True
        self.issuer_support = True

        async def redirect(callback, url):
            return await self.fake_browser_redirect(callback, url)

        with patch("tripo_studio_mcp.studio_auth.LoopbackCallback.redirect_handler", new=redirect):
            result = self.client.login()
        self.assertTrue(result["authentication_verified"])
        self.assertEqual(self.store.record["tokens"]["access_token"], "renewed-secret")
        self.assertEqual(self.store.record["client_info"]["client_id"], "studio-codex")
        self.assertEqual(self.store.record["oauth_metadata"]["token_endpoint"], "https://msapi.tripo3d.ai/oauth/token")
        self.assertEqual(self.store.saves, 1)
        self.assertEqual(self.calls(), [])
        self.assertFalse(any(request.url.path.endswith("register") for request, _ in self.requests))

    def test_sdk_rejects_wrong_state_or_issuer_and_retains_prior_credentials(self):
        self.oauth_login = True
        self.issuer_support = True
        original = dict(self.store.record)
        for invalid in ("state", "issuer"):
            self.requests.clear()

            async def redirect(callback, url):
                return await self.fake_browser_redirect(callback, url, wrong_state=invalid == "state", wrong_issuer=invalid == "issuer")

            with patch("tripo_studio_mcp.studio_auth.LoopbackCallback.redirect_handler", new=redirect):
                with self.assertRaisesRegex(StudioAuthError, "--studio-login") as raised:
                    self.client.login()
            self.assertNotIn("private-state", str(raised.exception))
            self.assertEqual(self.store.record, original)
            self.assertEqual(self.store.saves, 0)
            self.assertFalse(any(request.url.path == "/oauth/token" for request, _ in self.requests))

    def test_missing_authentication_fails_before_any_http(self):
        self.store.record = {}
        with self.assertRaisesRegex(StudioAuthError, "--studio-login"):
            self.client.list_tools()
        self.assertEqual(self.requests, [])

    def test_all_remote_tool_pages_are_listed_without_tool_execution(self):
        self.pages = True
        tools = self.client.list_tools()
        self.assertEqual([tool["name"] for tool in tools], ["tripo_text_to_model", "tripo_get_model_task"])
        self.assertEqual(self.calls(), [])

    def test_expired_token_renews_once_before_single_task_submission(self):
        self.store.record.update({
            "expires_at": time.time() - 60,
            "oauth_metadata": {
                "issuer": "https://msapi.tripo3d.ai",
                "authorization_endpoint": "https://msapi.tripo3d.ai/oauth/authorize",
                "token_endpoint": "https://msapi.tripo3d.ai/oauth/token",
                "response_types_supported": ["code"],
            },
            "auth_server_url": "https://msapi.tripo3d.ai",
        })
        result = self.client.call_tool("tripo_text_to_model", {})
        self.assertFalse(result["isError"])
        refreshes = [request for request, _ in self.requests if request.url.path == "/oauth/token"]
        self.assertEqual(len(refreshes), 1)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.calls()[0][0].headers["authorization"], "Bearer renewed-secret")
        self.assertEqual(self.store.record["tokens"]["refresh_token"], "studio-refresh")
        self.assertGreater(self.store.record["expires_at"], time.time())

    def test_unknown_remote_tool_does_not_submit(self):
        with self.assertRaisesRegex(StudioError, "not available"):
            self.client.call_tool("unknown", {})
        self.assertEqual(self.calls(), [])

    def test_sdk_logging_is_restored_and_does_not_log_request_secrets(self):
        import io

        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        logger = logging.getLogger("mcp.client.streamable_http")
        old_level, old_disabled = logger.level, logger.disabled
        logger.setLevel(logging.DEBUG)
        logger.addHandler(handler)
        try:
            self.client.call_tool("tripo_text_to_model", {"prompt": "private-prompt"})
            self.assertEqual(logger.disabled, old_disabled)
            self.assertNotIn("private-prompt", stream.getvalue())
            self.assertNotIn("studio-secret", stream.getvalue())
        finally:
            logger.removeHandler(handler)
            logger.setLevel(old_level)

    def test_synchronous_interface_can_be_called_from_async_host(self):
        async def call():
            return self.client.list_tools()

        result = asyncio.run(call())
        self.assertEqual(len(result), 1)


if __name__ == "__main__":
    unittest.main()
