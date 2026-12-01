"""Offline tests of dedicated Studio OAuth persistence and loopback callbacks."""

from __future__ import annotations

import asyncio
import ctypes
import importlib.util
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from tripo_studio_mcp.studio_auth import (
    FileCredentialStore,
    LoopbackCallback,
    MacKeychainCredentialStore,
    STUDIO_CLIENT_ID,
    STUDIO_SERVER_URL,
    StudioAuthError,
    StudioConfig,
    StudioError,
    StudioTokenStorage,
    refuse_interactive_callback,
    refuse_interactive_redirect,
)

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


class TestStudioConfig(unittest.TestCase):
    def test_pinned_resource_and_existing_state_environment(self):
        config = StudioConfig.from_env({"TRIPO_STATE_DIR": "work/state"})
        self.assertEqual(config.state_dir, Path("work/state/studio").absolute())
        self.assertEqual(config.server_url, STUDIO_SERVER_URL)
        self.assertEqual(config.client_id, STUDIO_CLIENT_ID)
        explicit = StudioConfig.from_env({"TRIPO_STATE_DIR": "ignored", "TRIPO_STUDIO_STATE_DIR": "work/own"})
        self.assertEqual(explicit.state_dir, Path("work/own").absolute())
        xdg = StudioConfig.from_env({"XDG_DATA_HOME": "work/xdg"})
        self.assertEqual(xdg.state_dir, Path("work/xdg/tripo-studio-mcp/studio").absolute())

    def test_invalid_timeout_or_resource_is_rejected_before_network(self):
        for value in ("nan", "inf", "-1", "0", "bad"):
            with self.assertRaises(StudioError):
                StudioConfig.from_env({"TRIPO_STUDIO_TIMEOUT_S": value})
        with self.assertRaises(StudioError):
            StudioConfig(Path("work/state"), server_url="https://example.com/mcp")
        with self.assertRaises(StudioError):
            StudioConfig(Path("work/state"), client_id="another-client")

    def test_configuration_does_not_create_state_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "not-created"
            StudioConfig.from_env({"TRIPO_STUDIO_STATE_DIR": str(path)})
            self.assertFalse(path.exists())


class TestFileCredentialStore(unittest.TestCase):
    def test_missing_read_is_side_effect_free_and_atomic_write_is_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "studio"
            store = FileCredentialStore(root)
            self.assertEqual(store.load(), {})
            self.assertFalse(root.exists())
            record = {"tokens": {"access_token": "private-access", "refresh_token": "private-refresh"}}
            store.save(record)
            self.assertEqual(store.load(), record)
            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(store.path.stat().st_mode), 0o600)
            store.save({"tokens": {"access_token": "replacement"}})
            self.assertEqual(store.load()["tokens"]["access_token"], "replacement")
            self.assertEqual([p.name for p in root.iterdir()], ["oauth.json"])

    def test_broad_permissions_invalid_data_and_symlinks_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "studio"
            store = FileCredentialStore(root)
            store.save({})
            store.path.chmod(0o644)
            with self.assertRaises(StudioAuthError):
                store.load()
            store.path.chmod(0o600)
            store.path.write_text("not-json-sensitive-token", encoding="utf-8")
            with self.assertRaises(StudioAuthError) as raised:
                store.load()
            self.assertNotIn("sensitive-token", str(raised.exception))
            store.path.unlink()
            outside = Path(tmp) / "outside"
            outside.write_text("{}", encoding="utf-8")
            store.path.symlink_to(outside)
            with self.assertRaises(StudioAuthError):
                store.load()
            root.chmod(0o755)
            with self.assertRaises(StudioAuthError):
                store.save({})

    def test_directory_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            target.mkdir(mode=0o700)
            link = Path(tmp) / "link"
            link.symlink_to(target, target_is_directory=True)
            with self.assertRaises(StudioAuthError):
                FileCredentialStore(link).save({})


class TestMacKeychainCredentialStore(unittest.TestCase):
    def setUp(self):
        self.raw = None
        self.buffers = []
        self.security = Mock()
        self.core = Mock()

        def find(_keychain, service_len, service, account_len, account, length, data, item):
            self.assertEqual(service[:service_len], b"tripo-api-studio-oauth")
            self.assertEqual(account[:account_len], b"studio-codex")
            if self.raw is None:
                return -25300
            buffer = ctypes.create_string_buffer(self.raw)
            self.buffers.append(buffer)
            ctypes.cast(length, ctypes.POINTER(ctypes.c_uint32))[0] = len(self.raw)
            ctypes.cast(data, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.addressof(buffer)
            ctypes.cast(item, ctypes.POINTER(ctypes.c_void_p))[0] = 42
            return 0

        def add(_keychain, _service_len, _service, _account_len, _account, size, data, _item):
            self.raw = data[:size]
            return 0

        def update(_item, _attrs, size, data):
            self.raw = data[:size]
            return 0

        self.security.SecKeychainFindGenericPassword.side_effect = find
        self.security.SecKeychainAddGenericPassword.side_effect = add
        self.security.SecKeychainItemModifyAttributesAndData.side_effect = update

    def test_native_add_update_and_read_never_use_subprocess_argv(self):
        with (
            patch("tripo_studio_mcp.studio_auth.ctypes.CDLL", side_effect=[self.security, self.core]),
            patch("subprocess.run", side_effect=AssertionError("Subprocess credential exposure")),
        ):
            store = MacKeychainCredentialStore()
            self.assertEqual(store.load(), {})
            first = {"tokens": {"access_token": "private-native-access"}}
            store.save(first)
            self.assertEqual(store.load(), first)
            second = {"tokens": {"access_token": "replacement-native-access"}}
            store.save(second)
            self.assertEqual(store.load(), second)
        self.security.SecKeychainAddGenericPassword.assert_called_once()
        self.security.SecKeychainItemModifyAttributesAndData.assert_called_once()
        self.assertGreaterEqual(self.security.SecKeychainItemFreeContent.call_count, 3)
        self.assertGreaterEqual(self.core.CFRelease.call_count, 3)

    def test_native_errors_are_sanitized_and_framework_load_is_lazy(self):
        with patch("tripo_studio_mcp.studio_auth.ctypes.CDLL", side_effect=OSError("sensitive detail")) as load:
            store = MacKeychainCredentialStore()
            load.assert_not_called()
            with self.assertRaises(StudioAuthError) as raised:
                store.load()
            self.assertNotIn("sensitive detail", str(raised.exception))


@unittest.skipUnless(_HAS_SDK, "Optional hybrid SDK is not installed")
class TestStudioTokenStorage(unittest.IsolatedAsyncioTestCase):
    async def test_static_public_client_prevents_dynamic_registration(self):
        store = MemoryStore()
        storage = StudioTokenStorage(store)
        client = await storage.get_client_info()
        self.assertEqual(client.client_id, STUDIO_CLIENT_ID)
        self.assertEqual(client.token_endpoint_auth_method, "none")
        self.assertIsNone(client.client_secret)
        await storage.set_client_info(client)
        self.assertEqual(store.record["client_info"]["client_id"], STUDIO_CLIENT_ID)
        self.assertIsNone(await storage.get_tokens())

    async def test_absolute_expiry_survives_process_restart(self):
        from mcp.shared.auth import OAuthToken

        store = MemoryStore()
        storage = StudioTokenStorage(store)
        with patch("tripo_studio_mcp.studio_auth.time.time", return_value=1000):
            await storage.set_tokens(OAuthToken(access_token="token", refresh_token="refresh", expires_in=90))
        self.assertEqual(store.record["expires_at"], 1090)
        with patch("tripo_studio_mcp.studio_auth.time.time", return_value=1040):
            self.assertEqual((await StudioTokenStorage(store).get_tokens()).expires_in, 50)
        with patch("tripo_studio_mcp.studio_auth.time.time", return_value=2000):
            self.assertEqual((await storage.get_tokens()).expires_in, 0)
        self.assertEqual((await storage.get_tokens()).refresh_token, "refresh")

    async def test_invalid_tokens_or_unexpected_client_do_not_leak(self):
        from mcp.shared.auth import OAuthClientInformationFull

        storage = StudioTokenStorage(MemoryStore({"tokens": {"token_type": "secret-invalid-type"}}))
        with self.assertRaises(StudioAuthError) as raised:
            await storage.get_tokens()
        self.assertNotIn("secret-invalid-type", str(raised.exception))
        for client in (
            OAuthClientInformationFull(client_id="unexpected"),
            OAuthClientInformationFull(client_id=STUDIO_CLIENT_ID, client_secret="secret"),
        ):
            with self.assertRaises(StudioAuthError):
                await storage.set_client_info(client)

    async def test_ordinary_handlers_never_open_browser(self):
        with patch("tripo_studio_mcp.studio_auth.webbrowser.open") as browser:
            with self.assertRaisesRegex(StudioAuthError, "--studio-login"):
                await refuse_interactive_redirect("https://example.test/?state=sensitive")
            with self.assertRaisesRegex(StudioAuthError, "--studio-login"):
                await refuse_interactive_callback()
            browser.assert_not_called()


@unittest.skipUnless(_HAS_SDK, "Optional hybrid SDK is not installed")
class TestLoopbackCallback(unittest.IsolatedAsyncioTestCase):
    async def send(self, callback, target):
        port = urlsplit(callback.redirect_uri).port
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(f"GET {target} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
        await writer.drain()
        response = await reader.read()
        writer.close()
        await writer.wait_closed()
        return response

    async def test_state_and_issuer_are_forwarded_exactly_to_sdk(self):
        async with LoopbackCallback(1) as callback:
            self.assertEqual(urlsplit(callback.redirect_uri).hostname, "127.0.0.1")
            response = await self.send(callback, "/callback?code=c%2B1&state=s%2B2&iss=https%3A%2F%2Fissuer.test")
            result = await callback.callback_handler()
            self.assertEqual((result.code, result.state, result.iss), ("c+1", "s+2", "https://issuer.test"))
            self.assertIn(b"200 OK", response)
            self.assertNotIn(b"c+1", response)
            self.assertIn(b"Cache-Control: no-store", response)
        with self.assertRaises(OSError):
            await asyncio.open_connection("127.0.0.1", urlsplit(callback.redirect_uri).port)

    async def test_invalid_path_duplicates_and_missing_state_do_not_complete(self):
        async with LoopbackCallback(1) as callback:
            for target in ("/other?code=x&state=y", "/callback?code=x", "/callback?code=x&code=y&state=z"):
                self.assertIn(b"400 Bad Request", await self.send(callback, target))
                self.assertFalse(callback._result.done())
            await self.send(callback, "/callback?code=x&state=y")
            self.assertEqual((await callback.callback_handler()).code, "x")

    async def test_denial_timeout_and_browser_failure_are_safe(self):
        async with LoopbackCallback(0.01) as callback:
            with self.assertRaisesRegex(StudioAuthError, "timed out"):
                await callback.callback_handler()
        async with LoopbackCallback(1) as callback:
            await self.send(callback, "/callback?error=access_denied&error_description=secret")
            with self.assertRaisesRegex(StudioAuthError, "denied") as raised:
                await callback.callback_handler()
            self.assertNotIn("secret", str(raised.exception))
            with patch("tripo_studio_mcp.studio_auth.webbrowser.open", return_value=False):
                with self.assertRaisesRegex(StudioAuthError, "could not be opened"):
                    await callback.redirect_handler("https://example.test/?state=private")


if __name__ == "__main__":
    unittest.main()
