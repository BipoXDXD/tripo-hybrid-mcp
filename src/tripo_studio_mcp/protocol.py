"""Spec-compliant MCP JSON-RPC 2.0 server over stdio (stdlib-only)."""

from __future__ import annotations

from dataclasses import dataclass
import json
import sys
from typing import Any, Callable, Iterable, TextIO

from tripo_studio_mcp import __version__

SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"

JSONRPC_VERSION = "2.0"
ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603

SERVER_INSTRUCTIONS = (
    "Tripo 1.3.0 is an API-first MCP with optional Studio OAuth tools.\n"
    "- Use tripo_hybrid_routes for explicit routes. API failures never switch to Studio.\n"
    "- API tools spend API credits; tripo_studio_* tools use the separate Studio subscription.\n"
    "- All paid operations default to offline dry-run. Obtain user approval before approved_spend=True.\n"
    "- API paid calls require max_credits covering the local estimated upper bound; unknown costs block.\n"
    "- Studio prices are dated references, not quotes. Known references require max_credits; unknown totals "
    "require explicit accept_unknown_cost=True and cannot promise a hard cap. Never assume approval from a balance.\n"
    "- Studio non-credit writes and transfer default to previews and require approved_write=True.\n"
    "- tripo_estimate_cost validates offline and keeps API and Studio totals separate; budgets are local estimates.\n"
    "- Paid and mutating endpoints never auto-retry. Studio writes with uncertain outcomes require explicit recovery.\n"
    "- API task IDs, Studio asset IDs and motion IDs are separate. Transfer owned files explicitly.\n"
    "- Studio OAuth uses --studio-login; ordinary tools never open a browser."
)


class ToolError(Exception):
    """Domain error raised by a tool; reported to the MCP client with isError=True."""


class ToolInputError(ToolError):
    """Invalid or missing tool arguments."""


@dataclass(frozen=True)
class ToolDefinition:
    """Metadata and handler for one MCP tool."""

    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], Any]
    annotations: dict[str, Any] | None = None

    def to_wire(self) -> dict[str, Any]:
        result = {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }
        if self.annotations is not None:
            result["annotations"] = self.annotations
        return result


class ToolRegistry:
    """Stores MCP tool definitions keyed by unique name."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolDefinition] = {}

    def register(self, tool: ToolDefinition) -> None:
        if tool.name in self._tools:
            raise ValueError(f"Duplicate tool name: {tool.name}")
        self._tools[tool.name] = tool

    def register_many(self, tools: Iterable[ToolDefinition]) -> None:
        for tool in tools:
            self.register(tool)

    def list_tools(self) -> list[dict[str, Any]]:
        return [tool.to_wire() for tool in self._tools.values()]

    def get(self, name: str) -> ToolDefinition | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return list(self._tools.keys())


class McpServer:
    """Dispatches MCP JSON-RPC 2.0 requests and writes NDJSON responses over stdio."""

    def __init__(
        self,
        registry: ToolRegistry,
        server_name: str = "tripo-studio-mcp",
        server_version: str = __version__,
        instructions: str = SERVER_INSTRUCTIONS,
        error_sanitizer: Callable[[str], str] | None = None,
    ) -> None:
        self._registry = registry
        self._server_name = server_name
        self._server_version = server_version
        self._instructions = instructions
        self._error_sanitizer = error_sanitizer

    def _sanitize(self, message: str) -> str:
        if self._error_sanitizer is not None:
            return self._error_sanitizer(message)
        return message

    def handle_line(self, raw_line: str) -> str | None:
        """Process one NDJSON line. Returns serialized response or None for notifications."""
        stripped = raw_line.strip()
        if not stripped:
            return None

        try:
            message = json.loads(stripped)
        except json.JSONDecodeError as exc:
            return json.dumps(_error_response(None, ERR_PARSE, f"Parse error: {exc}"))

        response = self.handle_message(message)
        if response is None:
            return None
        return json.dumps(response, ensure_ascii=False)

    def handle_message(self, message: Any) -> dict[str, Any] | None:
        """Process one decoded JSON-RPC message."""
        if not isinstance(message, dict) or message.get("jsonrpc") != JSONRPC_VERSION:
            request_id = message.get("id") if isinstance(message, dict) else None
            return _error_response(request_id, ERR_INVALID_REQUEST, "Invalid JSON-RPC 2.0 request")

        method = message.get("method")
        if not isinstance(method, str) or not method:
            return _error_response(message.get("id"), ERR_INVALID_REQUEST, "Missing method")

        is_notification = "id" not in message
        request_id = message.get("id")
        params = message.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            if is_notification:
                return None
            return _error_response(request_id, ERR_INVALID_PARAMS, "params must be an object")

        if method.startswith("notifications/"):
            return None

        if method == "initialize":
            result = self._handle_initialize(params)
            return None if is_notification else _ok_response(request_id, result)

        if method == "ping":
            return None if is_notification else _ok_response(request_id, {})

        if method == "tools/list":
            result = {"tools": self._registry.list_tools()}
            return None if is_notification else _ok_response(request_id, result)

        if method == "tools/call":
            if is_notification:
                return None
            return self._handle_tool_call(request_id, params)

        if is_notification:
            return None
        return _error_response(request_id, ERR_METHOD_NOT_FOUND, f"Unknown method: {method}")

    def run_stdio(
        self,
        input_stream: TextIO | None = None,
        output_stream: TextIO | None = None,
    ) -> None:
        """Read NDJSON requests line-by-line until EOF and emit responses."""
        stdin = input_stream or sys.stdin
        stdout = output_stream or sys.stdout
        for line in stdin:
            reply = self.handle_line(line)
            if reply is not None:
                stdout.write(reply + "\n")
                stdout.flush()

    def _handle_initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = params.get("protocolVersion")
        negotiated = (
            requested
            if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS
            else DEFAULT_PROTOCOL_VERSION
        )
        return {
            "protocolVersion": negotiated,
            "capabilities": {"tools": {}},
            "serverInfo": {
                "name": self._server_name,
                "version": self._server_version,
            },
            "instructions": self._instructions,
        }

    def _handle_tool_call(self, request_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            return _error_response(request_id, ERR_INVALID_PARAMS, "Missing tool name")

        tool = self._registry.get(name)
        if tool is None:
            return _error_response(request_id, ERR_INVALID_PARAMS, f"Unknown tool: {name}")

        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _error_response(request_id, ERR_INVALID_PARAMS, "arguments must be an object")

        try:
            outcome = tool.handler(arguments)
        except ToolError as exc:
            return _ok_response(
                request_id,
                _tool_text_result(self._sanitize(str(exc)), is_error=True),
            )
        except Exception as exc:  # noqa: BLE001 — isolate unexpected tool crash from server loop
            return _ok_response(
                request_id,
                _tool_text_result(
                    self._sanitize(f"Internal error in {name}: {exc}"),
                    is_error=True,
                ),
            )

        text = _serialize_payload(outcome)
        is_error = isinstance(outcome, dict) and outcome.get("isError") is True
        return _ok_response(request_id, _tool_text_result(text, is_error=is_error))


def _serialize_payload(payload: Any) -> str:
    if isinstance(payload, str):
        return payload
    return json.dumps(payload, indent=2, ensure_ascii=False)


def _ok_response(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "result": result}


def _error_response(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def _tool_text_result(text: str, *, is_error: bool) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": text}],
        "isError": is_error,
    }
