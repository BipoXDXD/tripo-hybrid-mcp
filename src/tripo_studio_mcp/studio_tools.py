"""Opt-in wrappers for exclusive Studio capabilities and their dependencies.

The bundled descriptors are the verified native MCP contract. Local controls
are additive and are removed before forwarding. No wrapper retries, switches
billing sources, polls, or performs automatic recovery writes.
"""

from __future__ import annotations

from copy import deepcopy
import importlib.resources
import json
import math
import re
from typing import Any, Protocol
from urllib.parse import urlsplit

from .protocol import ToolDefinition, ToolError, ToolInputError
from .security import redact_secrets
from .studio_pricing import (
    STUDIO_FREE_MUTATIONS, STUDIO_PAID_OPERATIONS, STUDIO_TOOL_OPERATIONS,
    get_studio_pricing, studio_operation,
)


class StudioToolClient(Protocol):
    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Return the unwrapped remote MCP CallToolResult, including isError."""


_LOCAL_CONTROLS = frozenset({
    "approved_spend", "max_credits", "accept_unknown_cost", "approved_write",
})
_SPENDING_PROPERTIES: dict[str, Any] = {
    "approved_spend": {
        "type": "boolean", "default": False,
        "description": "Explicitly authorize this Studio subscription write. False returns an offline dry run.",
    },
    "max_credits": {
        "type": "number", "minimum": 0,
        "description": "Local reference-credit limit only; this is not a server-enforced cap or a verified account charge. Cannot be used for an unknown total.",
    },
    "accept_unknown_cost": {
        "type": "boolean", "default": False,
        "description": "Explicitly accept an unknown Studio credit total; required only when no bounded reference estimate is available. Do not combine with max_credits in that case.",
    },
}
_WRITE_PROPERTIES = {
    "approved_write": {
        "type": "boolean", "default": False,
        "description": "Explicitly authorize this non-credit Studio mutation. False returns an offline dry run; membership/quota may still apply.",
    },
}
_SECRET_FIELDS = frozenset({
    "authorization", "cookie", "set_cookie", "set-cookie", "api_key", "apikey",
    "access_token", "refresh_token", "client_secret", "token", "upload_url",
    "object_key", "resource_key", "password", "secret", "signature",
    "api-key", "x-api-key", "x_amz_security_token", "x-amz-security-token",
})
_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_HEADER_RE = re.compile(
    r"(?i)\b(authorization|cookie|set-cookie|api[_-]?key|access_token|refresh_token|token|password|secret|signature)\s*[:=]\s*[^\r\n]+"
)


def load_studio_descriptors() -> list[dict[str, Any]]:
    """Load a fresh copy so local schema additions never modify the snapshot."""
    resource = importlib.resources.files("tripo_studio_mcp").joinpath("data/studio_tools.json")
    return json.loads(resource.read_text(encoding="utf-8"))["tools"]


def _get_descriptor(name: str) -> dict[str, Any]:
    operation = studio_operation(name)
    if operation not in STUDIO_TOOL_OPERATIONS:
        raise ToolInputError("Unsupported Studio operation.")
    return next(item for item in load_studio_descriptors()
                if item["name"] == f"tripo_{operation}")


def validate_studio_arguments(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Validate native arguments only, without local controls or network I/O."""
    descriptor = _get_descriptor(name)
    _validate_route_policy(studio_operation(name), arguments)
    _validate_arguments(arguments, _studio_input_schema(descriptor))
    return deepcopy(arguments)


def plan_studio_operation(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Plan any selected Studio tool offline, including normally live reads."""
    descriptor = _get_descriptor(name)
    remote_args = validate_studio_arguments(name, arguments)
    return {
        "origin": "studio", "billing_source": "studio_subscription",
        "remote_tool": descriptor["name"], "arguments": remote_args,
        "pricing": get_studio_pricing(name, remote_args), "dry_run": True,
    }


def _validate_arguments(arguments: dict[str, Any], schema: dict[str, Any]) -> None:
    # Optional dependencies must not make the baseline OpenAPI import fail.
    try:
        from jsonschema import Draft202012Validator, FormatChecker
        from jsonschema.exceptions import ValidationError
    except ImportError:
        raise ToolError("Studio schema validation requires the optional studio dependencies (jsonschema).") from None
    try:
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(arguments)
    except ValidationError as exc:
        # ValidationError.message can reproduce prompts, grant keys and URLs.
        path = ".".join(str(item) for item in exc.absolute_path) or "arguments"
        raise ToolInputError(f"Invalid Studio {path}: failed {exc.validator} validation.") from None
    _require_finite_numbers(arguments)
    key = arguments.get("idempotency_key")
    if key is not None and (not key.strip() or key != key.strip()):
        raise ToolInputError("idempotency_key must contain 1-128 characters without surrounding whitespace.")


def _validate_route_policy(operation: str, arguments: dict[str, Any]) -> None:
    """Keep preset animation on the preferred API route before any I/O."""
    if operation != "retarget_model" or not isinstance(arguments, dict):
        return
    motion_id = arguments.get("motion_id")
    if (arguments.get("motion_source") == "preset"
            or (isinstance(motion_id, str) and motion_id.lower().startswith("preset:"))):
        raise ToolInputError("Studio retarget accepts only custom user_generated motion asset UUIDs. Use tripo_animate on the API route for presets.")


def _studio_input_schema(descriptor: dict[str, Any]) -> dict[str, Any]:
    """Keep the remote contract and add the local custom-motion route boundary."""
    schema = deepcopy(descriptor["inputSchema"])
    if descriptor["name"] == "tripo_retarget_model":
        schema.setdefault("allOf", []).append({
            "properties": {
                "motion_source": {"const": "user_generated"},
                "motion_id": {"format": "uuid", "minLength": 36, "maxLength": 36},
            },
        })
    return schema


def _require_finite_numbers(value: Any) -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise ToolInputError("Studio arguments must contain only finite JSON numbers.")
    if isinstance(value, dict):
        for item in value.values():
            _require_finite_numbers(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _require_finite_numbers(item)


def _sanitize_error(value: Any) -> Any:
    """Preserve task/recovery fields while keeping credentials out of errors.

    This deliberately applies only to error results. Successful delivery keeps
    native signed URLs, upload grants and opaque resource keys intact.
    """
    if isinstance(value, dict):
        return {
            key: "[REDACTED]" if key.lower() in _SECRET_FIELDS else _sanitize_error(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_error(item) for item in value]
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            return json.dumps(_sanitize_error(parsed), ensure_ascii=False)
        text = redact_secrets(value)
        text = _HEADER_RE.sub(lambda match: f"{match.group(1)}: [REDACTED]", text)
        return _URL_RE.sub(lambda match: urlsplit(match.group(0)).path or "/", text)
    return value


def _dry_run(operation: str, args: dict[str, Any], pricing: dict[str, Any]) -> bool:
    """Apply authorization without pretending the local limit bounds billing."""
    if operation in STUDIO_FREE_MUTATIONS:
        return not args.get("approved_write", False)
    if operation not in STUDIO_PAID_OPERATIONS:
        return False
    if not args.get("approved_spend", False):
        return True
    reference = pricing["reference_cap_credits"]
    maximum = args.get("max_credits")
    if reference is None:
        if maximum is not None:
            raise ToolInputError("Studio cost is unknown; max_credits cannot establish a hard cap for this operation.")
        if not args.get("accept_unknown_cost", False):
            raise ToolInputError("Studio total cost is unknown; execution requires accept_unknown_cost=True and approved_spend=True.")
    elif maximum is None or maximum < reference:
        raise ToolInputError(f"max_credits must cover the local Studio reference of {reference} credits; it does not enforce remote billing.")
    return False


def _make_handler(client: StudioToolClient, descriptor: dict[str, Any],
                  schema: dict[str, Any], operation: str):
    def handle(arguments: dict[str, Any]) -> dict[str, Any]:
        _validate_route_policy(operation, arguments)
        _validate_arguments(arguments, schema)
        remote_args = {key: deepcopy(value) for key, value in arguments.items()
                       if key not in _LOCAL_CONTROLS}
        pricing = get_studio_pricing(operation, remote_args)
        envelope: dict[str, Any] = {
            "origin": "studio", "billing_source": "studio_subscription",
            "pricing": pricing, "remote_tool": descriptor["name"],
        }
        if _dry_run(operation, arguments, pricing):
            return {**envelope, "dry_run": True, "arguments": remote_args}
        # No retries or exception text: transport errors can contain credentials.
        try:
            response = client.call_tool(descriptor["name"], remote_args)
        except Exception:
            is_write = operation in STUDIO_PAID_OPERATIONS | STUDIO_FREE_MUTATIONS
            message = (
                "Studio write outcome and any charging are unconfirmed. No retry was attempted."
                if is_write else "Studio read failed. No retry was attempted."
            )
            response = {
                "isError": True,
                "content": [{"type": "text", "text": message}],
                "structuredContent": {
                    "error": "studio_transport_failed", "action": "report_only",
                },
            }
            if is_write and "idempotency_key" in remote_args:
                response["structuredContent"].update({
                    "action": "recover_task", "creation_tool": descriptor["name"],
                    "idempotency_key": remote_args["idempotency_key"],
                    "recovery_tool": (
                        "tripo_get_image_task_by_idempotency_key"
                        if operation in {"split_image", "upscale_image"}
                        else "tripo_get_model_task_by_idempotency_key"
                    ),
                })
        if not isinstance(response, dict):
            raise ToolError("Studio transport returned an invalid MCP result; no retry was attempted.")
        # isError is never consumed as success, including HTTP-200 tool errors.
        is_error = bool(response.get("isError", False))
        if is_error:
            response = _sanitize_error(response)
        return {**envelope, "dry_run": False, "response": response, "isError": is_error}
    return handle


def build_studio_tools(client: StudioToolClient) -> list[ToolDefinition]:
    """Expose 28 selected Studio tools, restricting retarget to custom motions."""
    descriptors = {item["name"]: item for item in load_studio_descriptors()}
    tools = []
    for operation in STUDIO_TOOL_OPERATIONS:
        descriptor = descriptors[f"tripo_{operation}"]
        schema = _studio_input_schema(descriptor)
        properties = schema.setdefault("properties", {})
        if operation in STUDIO_PAID_OPERATIONS:
            properties.update(deepcopy(_SPENDING_PROPERTIES))
            suffix = "Local paid writes default to an offline dry run; Studio reference controls do not guarantee an account-specific charge or remote cap."
        elif operation in STUDIO_FREE_MUTATIONS:
            properties.update(deepcopy(_WRITE_PROPERTIES))
            suffix = "Local non-credit mutations default to an offline dry run; approved_write=True authorizes the write, subject to Studio membership and quotas."
        else:
            suffix = "Read-only Studio subscription route; this cannot query OpenAPI tasks or balances."
        description = descriptor["description"]
        if operation == "retarget_model":
            description = (
                "Apply an owned custom motion asset to an already rigged Studio model. "
                "This local wrapper accepts only motion_source=user_generated and a motion asset UUID "
                "as motion_id, including task.motion_id delivered by Studio text_to_motion. "
                "Preset source and preset IDs are blocked here: use API tripo_animate for presets. "
                "Studio and OpenAPI asset IDs cannot be interchanged or automatically migrated. "
                "Produces a standalone skeleton-only animation clip, delivered by "
                "task.retarget_result.download_url with animation_clip and expires_at after success; "
                "Studio model export does not bake the animation. Supply a stable idempotency_key "
                "and recover uncertain submissions by the original key."
            )
        tools.append(ToolDefinition(
            name=f"tripo_studio_{operation}",
            description=f"{description} {suffix}",
            input_schema=schema,
            handler=_make_handler(client, descriptor, schema, operation),
            annotations=deepcopy(descriptor.get("annotations")),
        ))
    return tools
