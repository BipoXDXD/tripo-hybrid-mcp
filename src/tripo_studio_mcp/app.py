"""Application wiring for Tripo Studio MCP."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from tripo_studio_mcp.client import TripoClient
from tripo_studio_mcp.config import AppConfig
from tripo_studio_mcp.job_store import JobStore
from tripo_studio_mcp.protocol import McpServer, ToolRegistry
from tripo_studio_mcp.tools import build_tools


@dataclass(frozen=True)
class Application:
    """Assembled runtime components for Tripo Studio MCP."""

    config: AppConfig
    client: TripoClient
    job_store: JobStore
    registry: ToolRegistry
    server: McpServer


def build_application(
    config: AppConfig | None = None,
    *,
    client: TripoClient | None = None,
    job_store: JobStore | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    monotonic_fn: Callable[[], float] | None = None,
) -> Application:
    """Wire configuration, HTTP client, local job store, tool registry, and MCP server."""
    cfg = config if config is not None else AppConfig.from_env()
    tripo_client = client if client is not None else TripoClient(cfg)
    store = job_store if job_store is not None else JobStore(cfg.state_dir)

    registry = ToolRegistry()
    kwargs = {}
    if sleep_fn is not None:
        kwargs["sleep_fn"] = sleep_fn
    if monotonic_fn is not None:
        kwargs["monotonic_fn"] = monotonic_fn
    registry.register_many(build_tools(tripo_client, store, **kwargs))

    server = McpServer(registry, error_sanitizer=tripo_client.redact)
    return Application(
        config=cfg,
        client=tripo_client,
        job_store=store,
        registry=registry,
        server=server,
    )
