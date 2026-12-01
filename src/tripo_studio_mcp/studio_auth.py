"""Studio OAuth support with lazy SDK imports and a dedicated credential store.

The official MCP SDK owns OAuth discovery, PKCE, state/issuer validation and
refresh. This module supplies only persistence and the desktop callback pair.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import ctypes
import json
import math
import os
from pathlib import Path
import stat
import sys
import tempfile
import time
from typing import Any, Mapping
from urllib.parse import parse_qs, urlsplit
import webbrowser

from tripo_studio_mcp.protocol import ToolError

STUDIO_SERVER_URL = "https://msapi.tripo3d.ai/mcp"
STUDIO_CLIENT_ID = "studio-codex"
STUDIO_KEYCHAIN_SERVICE = "tripo-api-studio-oauth"
STUDIO_KEYCHAIN_ACCOUNT = STUDIO_CLIENT_ID
LOGIN_INSTRUCTION = "Run tripo-studio-mcp --studio-login to sign in to Tripo Studio."
_MAX_RECORD_BYTES = 256 * 1024


class StudioError(ToolError):
    """Safe error whose message never includes an OAuth response or token."""


class StudioAuthError(StudioError):
    """Studio credentials are missing, expired, or could not be stored safely."""


def _positive_seconds(value: str, name: str) -> float:
    try:
        parsed = float(value)
    except (ValueError, TypeError):
        raise StudioError(f"{name} must be a finite positive number.") from None
    if not math.isfinite(parsed) or parsed <= 0:
        raise StudioError(f"{name} must be a finite positive number.")
    return parsed


@dataclass(frozen=True)
class StudioConfig:
    """Local Studio settings. The OAuth resource and public client are pinned."""

    state_dir: Path
    server_url: str = STUDIO_SERVER_URL
    client_id: str = STUDIO_CLIENT_ID
    timeout_s: float = 120.0
    login_timeout_s: float = 300.0

    def __post_init__(self) -> None:
        if self.server_url != STUDIO_SERVER_URL or self.client_id != STUDIO_CLIENT_ID:
            raise StudioError("Studio OAuth uses the fixed official resource and studio-codex client.")
        for name in ("timeout_s", "login_timeout_s"):
            _positive_seconds(str(getattr(self, name)), name)
        object.__setattr__(self, "state_dir", Path(self.state_dir).expanduser().absolute())

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> StudioConfig:
        env = os.environ if env is None else env
        explicit = env.get("TRIPO_STUDIO_STATE_DIR", "").strip()
        parent = env.get("TRIPO_STATE_DIR", "").strip()
        xdg = env.get("XDG_DATA_HOME", "").strip()
        if explicit:
            state_dir = Path(explicit)
        elif parent:
            state_dir = Path(parent) / "studio"
        elif xdg:
            state_dir = Path(xdg) / "tripo-studio-mcp" / "studio"
        else:
            state_dir = Path.home() / ".local" / "share" / "tripo-studio-mcp" / "studio"
        return cls(
            state_dir=state_dir,
            timeout_s=_positive_seconds(env.get("TRIPO_STUDIO_TIMEOUT_S", "120"), "TRIPO_STUDIO_TIMEOUT_S"),
            login_timeout_s=_positive_seconds(
                env.get("TRIPO_STUDIO_LOGIN_TIMEOUT_S", "300"), "TRIPO_STUDIO_LOGIN_TIMEOUT_S"
            ),
        )


def require_sdk() -> None:
    """Keep the base API installation dependency-free until Studio is used."""
    try:
        import httpx2  # noqa: F401
        from mcp import Client  # noqa: F401
        from mcp.client.auth import OAuthClientProvider  # noqa: F401
    except ImportError:
        raise StudioError(
            "Studio requires the optional Studio dependencies. Install tripo-studio-mcp[studio]."
        ) from None


def _decode_record(raw: bytes) -> dict[str, Any]:
    if len(raw) > _MAX_RECORD_BYTES:
        raise StudioAuthError("Studio credential record is too large; sign in again.")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        raise StudioAuthError("Studio credential record is invalid; sign in again.") from None
    if not isinstance(data, dict):
        raise StudioAuthError("Studio credential record is invalid; sign in again.")
    return data


class FileCredentialStore:
    """Non-macOS fallback: atomic, owner-only local state with no symlink reads."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.path = state_dir / "oauth.json"

    def _check_directory(self, *, create: bool) -> bool:
        if create:
            self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            info = self.state_dir.lstat()
        except FileNotFoundError:
            return False
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_mode & 0o077
            or (hasattr(os, "getuid") and info.st_uid != os.getuid())
        ):
            raise StudioAuthError("Studio credential directory must be owned by you with mode 0700.")
        return True

    def load(self) -> dict[str, Any]:
        if not self._check_directory(create=False):
            return {}
        try:
            fd = os.open(self.path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            return {}
        except OSError:
            raise StudioAuthError("Studio credentials could not be read safely.") from None
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_mode & 0o077
                or (hasattr(os, "getuid") and info.st_uid != os.getuid())
            ):
                raise StudioAuthError("Studio credential file must be owned by you with mode 0600.")
            return _decode_record(stream.read(_MAX_RECORD_BYTES + 1))

    def save(self, record: dict[str, Any]) -> None:
        self._check_directory(create=True)
        raw = json.dumps(record, separators=(",", ":")).encode("utf-8")
        temp_name: str | None = None
        try:
            fd, temp_name = tempfile.mkstemp(prefix=".oauth-", dir=self.state_dir)
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, self.path)
            temp_name = None
        except OSError:
            raise StudioAuthError("Studio credentials could not be stored safely.") from None
        finally:
            if temp_name is not None:
                Path(temp_name).unlink(missing_ok=True)


class MacKeychainCredentialStore:
    """Use Security.framework directly; secrets never appear in process argv."""

    def __init__(self) -> None:
        self._security: Any = None
        self._core: Any = None

    def _load_frameworks(self) -> None:
        if self._security is not None:
            return
        try:
            security = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
            core = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
            security.SecKeychainFindGenericPassword.argtypes = [
                ctypes.c_void_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_uint32,
                ctypes.c_char_p, ctypes.POINTER(ctypes.c_uint32),
                ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
            ]
            security.SecKeychainFindGenericPassword.restype = ctypes.c_int32
            security.SecKeychainAddGenericPassword.argtypes = [
                ctypes.c_void_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_uint32,
                ctypes.c_char_p, ctypes.c_uint32, ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            security.SecKeychainAddGenericPassword.restype = ctypes.c_int32
            security.SecKeychainItemModifyAttributesAndData.argtypes = [
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
            ]
            security.SecKeychainItemModifyAttributesAndData.restype = ctypes.c_int32
            security.SecKeychainItemFreeContent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            security.SecKeychainItemFreeContent.restype = ctypes.c_int32
            core.CFRelease.argtypes = [ctypes.c_void_p]
            core.CFRelease.restype = None
            self._security, self._core = security, core
        except (OSError, AttributeError):
            raise StudioAuthError("macOS Keychain is unavailable; Studio credentials were not read.") from None

    def _find(self) -> tuple[int, bytes, Any]:
        self._load_frameworks()
        service = STUDIO_KEYCHAIN_SERVICE.encode()
        account = STUDIO_KEYCHAIN_ACCOUNT.encode()
        length, data, item = ctypes.c_uint32(), ctypes.c_void_p(), ctypes.c_void_p()
        status = self._security.SecKeychainFindGenericPassword(
            None, len(service), service, len(account), account,
            ctypes.byref(length), ctypes.byref(data), ctypes.byref(item),
        )
        try:
            if status == 0 and length.value > _MAX_RECORD_BYTES:
                raise StudioAuthError("Studio credential record is too large; sign in again.")
            raw = ctypes.string_at(data, length.value) if status == 0 else b""
        except BaseException:
            if item:
                self._core.CFRelease(item)
            raise
        finally:
            if data:
                self._security.SecKeychainItemFreeContent(None, data)
        return status, raw, item

    def load(self) -> dict[str, Any]:
        status, raw, item = self._find()
        try:
            if status == -25300:  # errSecItemNotFound
                return {}
            if status != 0:
                raise StudioAuthError(f"Studio Keychain read failed (status {status}).")
            return _decode_record(raw)
        finally:
            if item:
                self._core.CFRelease(item)

    def save(self, record: dict[str, Any]) -> None:
        raw = json.dumps(record, separators=(",", ":")).encode("utf-8")
        status, _old, item = self._find()
        try:
            if status == 0:
                status = self._security.SecKeychainItemModifyAttributesAndData(item, None, len(raw), raw)
            elif status == -25300:
                service = STUDIO_KEYCHAIN_SERVICE.encode()
                account = STUDIO_KEYCHAIN_ACCOUNT.encode()
                status = self._security.SecKeychainAddGenericPassword(
                    None, len(service), service, len(account), account, len(raw), raw, None,
                )
            if status != 0:
                raise StudioAuthError(f"Studio Keychain write failed (status {status}).")
        finally:
            if item:
                self._core.CFRelease(item)


def credential_store(config: StudioConfig) -> Any:
    return MacKeychainCredentialStore() if sys.platform == "darwin" else FileCredentialStore(config.state_dir)


class StudioTokenStorage:
    """The SDK's async TokenStorage protocol, backed by a dedicated record."""

    def __init__(self, backend: Any) -> None:
        self.backend = backend
        self.provider: Any = None

    async def get_tokens(self) -> Any:
        from mcp.shared.auth import OAuthToken

        record = self.backend.load()
        tokens = record.get("tokens")
        if not tokens:
            return None
        try:
            values = dict(tokens)
            if "expires_at" in record:
                values["expires_in"] = max(0, int(float(record["expires_at"]) - time.time()))
            return OAuthToken.model_validate(values)
        except (ValueError, TypeError):
            raise StudioAuthError("Studio credentials are invalid. " + LOGIN_INSTRUCTION) from None

    async def set_tokens(self, tokens: Any) -> None:
        record = self.backend.load()
        values = tokens.model_dump(mode="json", by_alias=True, exclude_none=True)
        record["tokens"] = values
        if values.get("expires_in") is not None:
            record["expires_at"] = time.time() + float(values["expires_in"])
        else:
            record.pop("expires_at", None)
        if self.provider is not None:
            context = self.provider.context
            if context.client_info is not None:
                record["client_info"] = context.client_info.model_dump(
                    mode="json", by_alias=True, exclude_none=True,
                )
            for field in ("oauth_metadata", "protected_resource_metadata"):
                metadata = getattr(context, field)
                if metadata is not None:
                    record[field] = metadata.model_dump(mode="json", by_alias=True, exclude_none=True)
            if context.auth_server_url is not None:
                record["auth_server_url"] = context.auth_server_url
        self.backend.save(record)

    async def get_client_info(self) -> Any:
        from mcp.shared.auth import OAuthClientInformationFull

        record = self.backend.load()
        values = record.get("client_info") or {
            "client_id": STUDIO_CLIENT_ID,
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
        }
        try:
            client = OAuthClientInformationFull.model_validate(values)
            if client.client_id != STUDIO_CLIENT_ID or client.client_secret:
                raise ValueError("Unexpected client registration")
            return client
        except (ValueError, TypeError):
            raise StudioAuthError("Studio public-client credentials are invalid; sign in again.") from None

    async def set_client_info(self, client_info: Any) -> None:
        if client_info.client_id != STUDIO_CLIENT_ID or client_info.client_secret:
            raise StudioAuthError("Studio OAuth refused an unexpected client registration.")
        record = self.backend.load()
        record["client_info"] = client_info.model_dump(mode="json", by_alias=True, exclude_none=True)
        self.backend.save(record)


async def refuse_interactive_redirect(_url: str) -> None:
    raise StudioAuthError("Tripo Studio requires an explicit sign-in. " + LOGIN_INSTRUCTION)


async def refuse_interactive_callback() -> Any:
    raise StudioAuthError("Tripo Studio requires an explicit sign-in. " + LOGIN_INSTRUCTION)


class LoopbackCallback:
    """One ephemeral IPv4 loopback listener, active only during explicit login."""

    def __init__(self, timeout_s: float) -> None:
        self.timeout_s = timeout_s
        self.redirect_uri = ""
        self._server: Any = None
        self._result: Any = None

    async def __aenter__(self) -> LoopbackCallback:
        self._result = asyncio.get_running_loop().create_future()
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0, limit=8192)
        port = self._server.sockets[0].getsockname()[1]
        self.redirect_uri = f"http://127.0.0.1:{port}/callback"
        return self

    async def __aexit__(self, *_args: Any) -> None:
        self._server.close()
        await self._server.wait_closed()
        if not self._result.done():
            self._result.cancel()

    async def redirect_handler(self, url: str) -> None:
        # Never print the URL: it contains state and the PKCE challenge.
        if not webbrowser.open(url, new=2):
            raise StudioAuthError("The browser could not be opened for Studio sign-in.")

    async def callback_handler(self) -> Any:
        try:
            return await asyncio.wait_for(asyncio.shield(self._result), timeout=self.timeout_s)
        except TimeoutError:
            raise StudioAuthError("Studio sign-in timed out. " + LOGIN_INSTRUCTION) from None

    async def _handle(self, reader: Any, writer: Any) -> None:
        from mcp.client.auth import AuthorizationCodeResult

        status, message = "400 Bad Request", "Sign-in callback was invalid."
        try:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
            method, target, _version = header.split(b"\r\n", 1)[0].decode("ascii").split(" ")
            parsed = urlsplit(target)
            params = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=20)
            valid = (
                method == "GET" and parsed.path == "/callback" and not parsed.scheme
                and not parsed.netloc and not self._result.done()
                and len(params.get("code", [])) == 1 and bool(params["code"][0])
                and len(params.get("state", [])) == 1 and bool(params["state"][0])
                and len(params.get("iss", [])) <= 1 and not params.get("error")
            )
            if valid:
                self._result.set_result(AuthorizationCodeResult(
                    code=params["code"][0], state=params["state"][0], iss=params.get("iss", [None])[0],
                ))
                status, message = "200 OK", "Studio sign-in received. You can close this window."
            elif params.get("error") and not self._result.done():
                self._result.set_exception(StudioAuthError("Studio sign-in was denied. " + LOGIN_INSTRUCTION))
        except (ValueError, UnicodeError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
            pass
        finally:
            body = message.encode("utf-8")
            writer.write((
                f"HTTP/1.1 {status}\r\nContent-Type: text/plain; charset=utf-8\r\n"
                f"Content-Length: {len(body)}\r\nCache-Control: no-store\r\n"
                "Referrer-Policy: no-referrer\r\nConnection: close\r\n\r\n"
            ).encode("ascii") + body)
            try:
                await writer.drain()
            except (ConnectionError, OSError):
                pass
            writer.close()
            await writer.wait_closed()
