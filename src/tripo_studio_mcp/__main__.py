"""CLI and stdio MCP entrypoint for Tripo Studio MCP."""

from __future__ import annotations

import argparse
import json
import signal
import sys

from tripo_studio_mcp import __version__
from tripo_studio_mcp.app import build_application
from tripo_studio_mcp.config import AppConfig
from tripo_studio_mcp.protocol import ToolError


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="tripo-studio-mcp",
        description="API-first Tripo MCP with explicit optional Studio OAuth capabilities.",
    )
    parser.add_argument(
        "--region",
        choices=["ov", "cn"],
        default=None,
        help="Tripo OpenAPI region override ('ov' = openapi.tripo3d.ai, 'cn' = openapi.tripo3d.com).",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Default directory for downloaded assets (overrides TRIPO_OUTPUT_DIR).",
    )
    parser.add_argument(
        "--list-tools",
        action="store_true",
        help="Print JSON tool catalog and exit.",
    )
    parser.add_argument("--api-only", action="store_true", help="Expose API tools without Studio wrappers or OAuth dependencies.")
    auth = parser.add_mutually_exclusive_group()
    auth.add_argument("--studio-login", action="store_true", help="Explicitly sign in to Studio OAuth using the browser (free).")
    auth.add_argument("--studio-status", action="store_true", help="Inspect local Studio credential presence without revealing credentials.")
    parser.add_argument(
        "--version",
        action="version",
        version=f"tripo-studio-mcp {__version__}",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        config = AppConfig.from_env(
            region_override=args.region,
            output_dir_override=args.output_dir,
        )
    except ToolError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    if args.studio_login or args.studio_status:
        from tripo_studio_mcp.studio_client import StudioClient

        try:
            client = StudioClient()
            result = client.login() if args.studio_login else client.status()
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        except ToolError as exc:
            print(str(exc), file=sys.stderr)
            return 2

    app = build_application(config=config, studio_enabled=False if args.api_only else None)

    if args.list_tools:
        payload = {
            "version": __version__,
            "count": len(app.registry.names()),
            "tools": app.registry.list_tools(),
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    def _shutdown(*_: object) -> None:
        sys.exit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    app.server.run_stdio()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
