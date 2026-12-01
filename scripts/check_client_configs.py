#!/usr/bin/env python3
"""Validate the four example configurations without editing client settings.

The default check is offline and only parses repository files. --smoke starts
each configured command (uvx may fetch the pinned package), then exercises MCP
initialization, discovery and two strictly local tools. --executable PATH uses
an already installed entry point instead, for a fully local transport check.
Neither smoke mode runs a model client, authenticates or calls a Tripo service.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import queue
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
PINNED_REQUIREMENT = (
    "tripo-studio-mcp[studio] @ "
    "git+https://github.com/BipoXDXD/tripo-hybrid-mcp.git@v1.3.0"
)
EXPECTED_ARGS = ["--from", PINNED_REQUIREMENT, "tripo-studio-mcp"]
SAFE_ENV = {"PYTHONUTF8": "1", "TRIPO_REGION": "ov", "TRIPO_KEYCHAIN_SERVICE": "tripo-api-key"}
FILES = (
    ("claude-code", "claude-code.mcp.json"),
    ("codex", "codex.config.toml"),
    ("cursor", "cursor.mcp.json"),
    ("antigravity", "antigravity.mcp_config.json"),
)
MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class CheckError(Exception):
    """Expected configuration or smoke failure, safe to display."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise CheckError(message)


def read_configs() -> list[tuple[str, dict[str, Any]]]:
    configs = []
    for client, filename in FILES:
        text = (ROOT / "examples" / "clients" / filename).read_text(encoding="utf-8")
        if filename.endswith(".toml"):
            document = tomllib.loads(text)
            require(set(document) == {"mcp_servers"}, "Unexpected Codex config root")
            servers = document["mcp_servers"]
        else:
            document = json.loads(text)
            require(isinstance(document, dict) and set(document) == {"mcpServers"},
                    "Unexpected JSON client config root")
            servers = document["mcpServers"]
        require(isinstance(servers, dict) and set(servers) == {"tripo-hybrid"},
                "Each example must configure only tripo-hybrid")
        server = servers["tripo-hybrid"]
        require(isinstance(server, dict), "Server config must be an object")
        require(server.get("command") == "uvx", "Examples must use uvx")
        require(server.get("args") == EXPECTED_ARGS, "Example package pin or arguments differ")
        require(server.get("env") == SAFE_ENV, "Example environment must contain only safe defaults")
        expected_fields = {"command", "args", "env"}
        if client in {"claude-code", "cursor"}:
            require(server.get("type") == "stdio", "Client transport must be stdio")
            expected_fields.add("type")
        elif client == "codex":
            require(server.get("env_vars") == ["TRIPO_API_KEY"], "Codex must allow forwarding TRIPO_API_KEY")
            require(server.get("startup_timeout_sec") == 120, "Codex startup timeout must allow first uvx setup")
            expected_fields |= {"env_vars", "startup_timeout_sec"}
        require(set(server) == expected_fields, "Unexpected client config field")
        configs.append((client, server))
    return configs


class StdioClient:
    """Small bounded JSON-RPC client for this server's newline stdio transport."""

    def __init__(self, command: list[str], env: dict[str, str], cwd: Path, timeout: float):
        self.timeout = timeout
        self.next_id = 0
        self.responses: queue.Queue[bytes | None] = queue.Queue()
        # The server's raw stderr is intentionally not copied into reports: it
        # can contain dependency-manager output or environment-specific paths.
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, env=env, cwd=cwd)
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        assert self.process.stdout is not None
        for _ in range(64):
            line = self.process.stdout.readline(MAX_RESPONSE_BYTES + 1)
            self.responses.put(line or None)
            if not line or len(line) > MAX_RESPONSE_BYTES:
                return

    def send(self, message: dict[str, Any]) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
        self.process.stdin.flush()

    def notify(self, method: str) -> None:
        self.send({"jsonrpc": "2.0", "method": method, "params": {}})

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.next_id += 1
        request_id = self.next_id
        self.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + self.timeout
        for _ in range(32):
            try:
                raw = self.responses.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                raise CheckError("Timed out waiting for MCP response") from None
            require(raw is not None, "MCP process exited before responding")
            require(len(raw) <= MAX_RESPONSE_BYTES, "MCP response exceeded the size limit")
            try:
                response = json.loads(raw)
            except (ValueError, UnicodeError):
                raise CheckError("MCP stdout contained an invalid JSON message") from None
            require(isinstance(response, dict) and response.get("jsonrpc") == "2.0", "Invalid JSON-RPC response")
            if "id" not in response:
                continue
            require(response["id"] == request_id and "error" not in response,
                    "MCP request failed or returned the wrong response ID")
            result = response.get("result")
            require(isinstance(result, dict), "MCP result must be an object")
            return result
        raise CheckError("MCP sent too many unrelated messages")

    def local_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        require(name in {"tripo_hybrid_routes", "tripo_inspect_model"}, "Smoke checks may call only local tools")
        result = self.request("tools/call", {"name": name, "arguments": arguments})
        require(result.get("isError") is False, "Local MCP tool reported an error")
        content = result.get("content")
        require(isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict)
                and content[0].get("type") == "text", "Unexpected local MCP tool content")
        try:
            payload = json.loads(content[0]["text"])
        except (KeyError, ValueError, TypeError):
            raise CheckError("Local MCP tool returned invalid JSON content") from None
        require(isinstance(payload, dict), "Local MCP tool payload must be an object")
        return payload

    def close(self) -> None:
        if self.process.stdin is not None:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        self.reader.join(timeout=2)
        if self.process.stdout is not None:
            self.process.stdout.close()


def smoke(configs: list[tuple[str, dict[str, Any]]], executable: str | None,
          timeout: float) -> list[dict[str, Any]]:
    scratch = ROOT / "work" / "client-config-check"
    scratch.mkdir(parents=True, exist_ok=True)
    cache = scratch / "uv-cache"
    results = []
    for client, server in configs:
        with tempfile.TemporaryDirectory(prefix=client + "-", dir=scratch) as temporary:
            directory = Path(temporary)
            # No API credentials or caller Tripo overrides are needed for the
            # selected local tools. Keep runtime files/caches inside this repo.
            env = {key: value for key, value in os.environ.items() if not key.startswith("TRIPO_")}
            env.update(server["env"])
            env.update({"TRIPO_OUTPUT_DIR": str(directory / "outputs"),
                        "TRIPO_STATE_DIR": str(directory / "state"), "TMPDIR": str(directory),
                        "PYTHONDONTWRITEBYTECODE": "1",
                        "UV_CACHE_DIR": str(cache), "UV_NO_PROGRESS": "1",
                        "UV_PYTHON_INSTALL_DIR": str(scratch / "uv-python"),
                        "XDG_CACHE_HOME": str(scratch / "cache")})
            command = [str(Path(executable).expanduser().resolve())] if executable else [server["command"], *server["args"]]
            fixture = directory / "smoke.glb"
            data = b'{"asset":{"version":"2.0"}}'
            data += b" " * (-len(data) % 4)
            raw = struct.pack("<4sIIII", b"glTF", 2, 20 + len(data), len(data), 0x4E4F534A) + data
            fixture.write_bytes(raw)
            connection = StdioClient(command, env, directory, timeout)
            try:
                initialized = connection.request("initialize", {"protocolVersion": "2025-03-26",
                    "capabilities": {}, "clientInfo": {"name": "tripo-client-config-check", "version": "1.0"}})
                require(initialized.get("protocolVersion") == "2025-03-26", "MCP protocol negotiation failed")
                info = initialized.get("serverInfo", {})
                require(isinstance(info, dict) and info.get("version") == "1.3.0", "Expected Tripo server version 1.3.0")
                require("tools" in initialized.get("capabilities", {}), "Server did not advertise tools")
                connection.notify("notifications/initialized")
                catalog = connection.request("tools/list", {})
                tools = catalog.get("tools")
                require(isinstance(tools, list) and all(isinstance(tool, dict) for tool in tools), "Invalid MCP tool catalog")
                names = {tool.get("name") for tool in tools}
                require(len(tools) == 60 and len(names) == 60, "Expected 60 distinct hybrid tools")
                require({"tripo_hybrid_routes", "tripo_inspect_model"} <= names, "Required local tools are missing")
                routes = connection.local_tool("tripo_hybrid_routes", {})
                require(routes.get("policy") == "api_first_explicit_studio" and routes.get("studio_enabled") is True
                        and routes.get("automatic_provider_fallback") is False, "Hybrid routes check failed")
                inspection = connection.local_tool("tripo_inspect_model", {"file_path": str(fixture)})
                require(inspection.get("origin") == "local" and inspection.get("billing_source") == "none"
                        and inspection.get("credits_consumed") == 0, "Inspection must be local and free")
                require(inspection.get("inspection", {}).get("sha256") == hashlib.sha256(raw).hexdigest()
                        and fixture.read_bytes() == raw, "Inspection failed to preserve or identify the local fixture")
                results.append({"client": client, "version": info["version"], "tools": len(tools),
                                "initialize": "passed", "tools_list": "passed", "local_routes": "passed",
                                "local_inspection": "passed", "fixture_unchanged": True})
            finally:
                connection.close()
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--smoke", action="store_true", help="Run the configured uvx commands; may fetch the pinned package.")
    parser.add_argument("--executable", help="Use an installed MCP entry point instead of uvx; implies --smoke and avoids package fetching.")
    parser.add_argument("--timeout", type=float, default=120, help="Seconds per MCP response (default: 120).")
    args = parser.parse_args()
    try:
        require(math.isfinite(args.timeout) and 0 < args.timeout <= 600, "Timeout must be finite and between 0 and 600 seconds")
        configs = read_configs()
        mode = "stdio_executable_override" if args.executable else "stdio_template_commands" if args.smoke else "static_offline"
        results = smoke(configs, args.executable, args.timeout) if args.smoke or args.executable else []
        print(json.dumps({"mode": mode, "configs_checked": len(configs), "configuration_checks": "passed",
                          "stdio_results": results, "remote_tripo_calls": 0,
                          "native_client_ui_tested": False}, indent=2))
        return 0
    except CheckError as error:
        print(f"Client config check failed: {error}", file=sys.stderr)
    except (OSError, ValueError, TypeError, BrokenPipeError):
        print("Client config check failed: invalid file, missing executable or interrupted MCP process", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
