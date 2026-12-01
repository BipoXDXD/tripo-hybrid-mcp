"""Synchronous facade for the official OAuth-authenticated Tripo Studio MCP.

Base OpenAPI tools import this module without installing the optional SDK. A
single operation uses one SDK session, authenticates on free requests, then
freezes authorization before submitting any tools/call request exactly once.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import logging
from typing import Any, Callable

from tripo_studio_mcp.studio_auth import (
    LOGIN_INSTRUCTION,
    LoopbackCallback,
    STUDIO_KEYCHAIN_ACCOUNT,
    STUDIO_KEYCHAIN_SERVICE,
    StudioAuthError,
    StudioConfig,
    StudioError,
    StudioTokenStorage,
    credential_store,
    refuse_interactive_callback,
    refuse_interactive_redirect,
    require_sdk,
)


@contextmanager
def _quiet_sdk_logs() -> Any:
    """SDK debug/error logs may contain complete OAuth responses and payloads."""
    loggers = [
        logger for name, logger in logging.Logger.manager.loggerDict.copy().items()
        if isinstance(logger, logging.Logger)
        and (name in {"mcp", "client"} or name.startswith("mcp.") or name.startswith(("httpx2", "httpcore2")))
    ]
    prior = [(logger, logger.disabled) for logger in loggers]
    try:
        for logger in loggers:
            logger.disabled = True
        yield
    finally:
        for logger, disabled in prior:
            logger.disabled = disabled


def _run_sync(factory: Callable[[], Any]) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(factory())
    # The public wrapper is synchronous; a host may itself have an active loop.
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="tripo-studio") as executor:
        return executor.submit(lambda: asyncio.run(factory())).result()


def _walk_errors(exc: BaseException) -> Any:
    yield exc
    for child in getattr(exc, "exceptions", ()):
        yield from _walk_errors(child)


class StudioClient:
    """Lazy official Studio transport; ordinary tool calls never open a browser."""

    def __init__(self, config: StudioConfig | None = None) -> None:
        self._config = config

    @property
    def config(self) -> StudioConfig:
        if self._config is None:
            self._config = StudioConfig.from_env()
        return self._config

    def status(self) -> dict[str, Any]:
        """Report local credential presence, without asserting authentication."""
        import sys

        store = credential_store(self.config)
        record = store.load()
        values = record.get("tokens")
        present = isinstance(values, dict) and bool(values.get("access_token"))
        storage: dict[str, str] = {"kind": "macos-keychain" if sys.platform == "darwin" else "protected-file"}
        if sys.platform == "darwin":
            storage.update(service=STUDIO_KEYCHAIN_SERVICE, account=STUDIO_KEYCHAIN_ACCOUNT)
        else:
            storage["path"] = str(self.config.state_dir / "oauth.json")
        return {
            "server_url": self.config.server_url,
            "client_id": self.config.client_id,
            "credentials_present": present,
            "authentication_verified": False,
            "storage": storage,
            "login_command": "tripo-studio-mcp --studio-login",
        }

    def login(self) -> dict[str, Any]:
        """Explicitly sign in via the browser; verify only with free tools/list."""
        return self._execute(lambda: self._login())

    def list_tools(self) -> list[dict[str, Any]]:
        return self._execute(lambda: self._request())

    def call_tool(self, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        if not isinstance(name, str) or not name:
            raise StudioError("A Studio tool name is required.")
        if args is not None and not isinstance(args, dict):
            raise StudioError("Studio tool arguments must be an object.")
        return self._execute(lambda: self._request(name, {} if args is None else args))

    def _execute(self, factory: Callable[[], Any]) -> Any:
        require_sdk()
        try:
            with _quiet_sdk_logs():
                return _run_sync(factory)
        except StudioError:
            raise
        except Exception as exc:
            # SDK errors can embed token responses, redirect URLs or headers.
            # Preserve our safe errors even when an AnyIO task group wraps them.
            for error in _walk_errors(exc):
                if isinstance(error, StudioError):
                    raise error from None
            from mcp.client.auth import OAuthFlowError

            if any(isinstance(error, OAuthFlowError) for error in _walk_errors(exc)):
                raise StudioAuthError("Studio authentication failed. " + LOGIN_INSTRUCTION) from None
            raise StudioError(
                "Studio request failed. No tool call was retried. If a write was interrupted, "
                "check Studio tasks before submitting it again."
            ) from None

    async def _make_provider(self, store: Any, callback: LoopbackCallback | None = None) -> Any:
        from mcp.client.auth import OAuthClientProvider
        from mcp.shared.auth import OAuthClientMetadata, OAuthMetadata, ProtectedResourceMetadata

        storage = StudioTokenStorage(store)
        provider = OAuthClientProvider(
            self.config.server_url,
            OAuthClientMetadata(
                redirect_uris=[callback.redirect_uri] if callback else None,
                token_endpoint_auth_method="none",
                grant_types=["authorization_code", "refresh_token"],
                client_name="Tripo Studio MCP",
            ),
            storage,
            redirect_handler=callback.redirect_handler if callback else refuse_interactive_redirect,
            callback_handler=callback.callback_handler if callback else refuse_interactive_callback,
        )
        storage.provider = provider
        # SDK 2.3 initializes stored tokens without restoring their absolute
        # expiry, and defaults refresh to /token without retained discovery.
        # Restore its own validated models so it can renew before any task POST.
        record = store.load()
        try:
            for field, model in (
                ("oauth_metadata", OAuthMetadata),
                ("protected_resource_metadata", ProtectedResourceMetadata),
            ):
                if record.get(field):
                    setattr(provider.context, field, model.model_validate(record[field]))
            provider.context.auth_server_url = record.get("auth_server_url")
            tokens = await storage.get_tokens()
            if tokens is not None:
                provider.context.update_token_expiry(tokens)
        except (ValueError, TypeError):
            raise StudioAuthError("Studio credentials are invalid. " + LOGIN_INSTRUCTION) from None
        return provider

    async def _login(self) -> dict[str, Any]:
        # An in-memory staging record prevents partial login from replacing a
        # working credential. Persist only after the free authenticated probe.
        class StagingStore:
            def __init__(self) -> None:
                self.record: dict[str, Any] = {}

            def load(self) -> dict[str, Any]:
                return dict(self.record)

            def save(self, record: dict[str, Any]) -> None:
                self.record = dict(record)

        staged = StagingStore()
        async with LoopbackCallback(self.config.login_timeout_s) as callback:
            provider = await self._make_provider(staged, callback)
            tools = await self._session_request(provider)
        if not staged.record.get("tokens", {}).get("access_token"):
            raise StudioAuthError("Studio sign-in did not provide credentials. " + LOGIN_INSTRUCTION)
        credential_store(self.config).save(staged.record)
        return {
            "server_url": self.config.server_url,
            "client_id": self.config.client_id,
            "credentials_present": True,
            "authentication_verified": True,
            "tool_count": len(tools),
        }

    async def _request(self, name: str | None = None, args: dict[str, Any] | None = None) -> Any:
        store = credential_store(self.config)
        record = store.load()
        if not isinstance(record.get("tokens"), dict) or not record["tokens"].get("access_token"):
            raise StudioAuthError("Tripo Studio credentials are missing. " + LOGIN_INSTRUCTION)
        provider = await self._make_provider(store)
        return await self._session_request(provider, name, args)

    async def _session_request(self, provider: Any, name: str | None = None, args: dict[str, Any] | None = None) -> Any:
        import httpx2
        from mcp import Client
        from mcp.client.streamable_http import streamable_http_client

        async with httpx2.AsyncClient(
            auth=provider,
            timeout=httpx2.Timeout(self.config.timeout_s),
            follow_redirects=False,
            trust_env=False,
        ) as http_client:
            transport = streamable_http_client(
                self.config.server_url, http_client=http_client, terminate_on_close=False,
            )
            async with Client(transport, read_timeout_seconds=self.config.timeout_s, cache=None) as client:
                tools: list[dict[str, Any]] = []
                cursor = None
                seen: set[str] = set()
                while True:
                    listing = await client.list_tools(cursor=cursor)
                    tools.extend(tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in listing.tools)
                    cursor = listing.next_cursor
                    if cursor is None:
                        break
                    if cursor in seen or len(seen) >= 100:
                        raise StudioError("Studio tools/list returned invalid pagination.")
                    seen.add(cursor)
                if name is None:
                    return tools
                if not any(tool.get("name") == name for tool in tools):
                    raise StudioError("The requested tool is not available on this Studio account.")
                tokens = provider.context.current_tokens
                if tokens is None or not tokens.access_token:
                    raise StudioAuthError("Studio authentication is unavailable. " + LOGIN_INSTRUCTION)
                # The OAuth SDK retries after a 401 authorization flow. Limit
                # that behavior to free probes: a task submission gets one
                # fixed Bearer request, so a 401 cannot replay a paid write.
                http_client.auth = None
                http_client.headers["Authorization"] = "Bearer " + tokens.access_token
                # The SDK otherwise follows same-origin 307/308 responses even
                # with follow_redirects=False. A submission must not be resent.
                http_client.max_redirects = 0
                # Client.call_tool also has automatic input/header recovery
                # loops. The session layer submits tools/call exactly once.
                result = await client.session.call_tool(name, args, read_timeout_seconds=self.config.timeout_s)
                return result.model_dump(mode="json", by_alias=True, exclude_none=True)
