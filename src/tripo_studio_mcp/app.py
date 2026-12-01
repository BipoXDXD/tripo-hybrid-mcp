"""Application wiring for Tripo Studio MCP."""

from __future__ import annotations

from dataclasses import dataclass
import os
from typing import Any, Callable

from tripo_studio_mcp.client import TripoClient
from tripo_studio_mcp.config import AppConfig
from tripo_studio_mcp.costing import build_cost_tool
from tripo_studio_mcp.hybrid import build_routes_tool, label_api_tool
from tripo_studio_mcp.inspection_tools import build_inspection_tool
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
    studio_client: Any = None


def build_application(
    config: AppConfig | None = None,
    *,
    client: TripoClient | None = None,
    job_store: JobStore | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    monotonic_fn: Callable[[], float] | None = None,
    studio_client: Any = None,
    studio_enabled: bool | None = None,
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
    registry.register_many(label_api_tool(tool) for tool in build_tools(tripo_client, store, **kwargs))
    if studio_enabled is None:
        studio_enabled = os.environ.get("TRIPO_STUDIO_ENABLED", "1").strip().lower() not in {"0", "false", "no"}
    if studio_enabled:
        from tripo_studio_mcp.studio_client import StudioClient
        from tripo_studio_mcp.studio_tools import build_studio_tools
        from tripo_studio_mcp.studio_transfer import build_transfer_tool

        studio_client = studio_client if studio_client is not None else StudioClient()
        registry.register_many(build_studio_tools(studio_client))
        registry.register(build_transfer_tool(tripo_client, studio_client, cfg))
    registry.register(build_inspection_tool())
    registry.register(build_routes_tool(registry, studio_enabled=studio_enabled))
    registry.register(build_cost_tool(registry))

    server = McpServer(registry, error_sanitizer=tripo_client.redact)
    return Application(
        config=cfg,
        client=tripo_client,
        job_store=store,
        registry=registry,
        server=server,
        studio_client=studio_client,
    )
