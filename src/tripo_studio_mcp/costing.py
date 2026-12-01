"""Offline cost planning through the same validated dry runs used for execution."""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
import math
from typing import Any

from tripo_studio_mcp.protocol import ToolDefinition, ToolInputError, ToolRegistry
from tripo_studio_mcp.security import offline_url_validation


PAID_TOOLS = (
    "tripo_text_to_3d", "tripo_image_to_3d", "tripo_multiview_to_3d",
    "tripo_image_to_splat", "tripo_generate_image", "tripo_image_to_multiview",
    "tripo_edit_multiview", "tripo_texture", "tripo_convert", "tripo_decimate",
    "tripo_smart_uv", "tripo_segment", "tripo_mesh_complete",
    "tripo_smart_segment", "tripo_rig", "tripo_animate",
)


def _usd(credits: int | float | None) -> str | None:
    return None if credits is None else str((Decimal(str(credits)) / 100).quantize(Decimal("0.01")))


def build_cost_tool(registry: ToolRegistry) -> ToolDefinition:
    """Build a planner which can never invoke a free upload or a paid submission."""

    studio_tools = tuple(name for name in registry.names() if name.startswith("tripo_studio_"))
    local_tools = ("tripo_inspect_model",) if registry.get("tripo_inspect_model") else ()
    supported = PAID_TOOLS + studio_tools + local_tools

    def estimate(args: dict[str, Any]) -> dict[str, Any]:
        unexpected = set(args) - {"steps", "budget_credits", "studio_budget_credits"}
        if unexpected:
            raise ToolInputError(f"Unknown cost planner arguments: {', '.join(sorted(unexpected))}")
        steps = args.get("steps")
        if not isinstance(steps, list) or not 1 <= len(steps) <= 32:
            raise ToolInputError("steps must contain 1 to 32 operations")
        budget = args.get("budget_credits")
        studio_budget = args.get("studio_budget_credits")
        for field, value in (("budget_credits", budget), ("studio_budget_credits", studio_budget)):
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, (int, float))
                or (isinstance(value, float) and not math.isfinite(value)) or value < 0
            ):
                raise ToolInputError(f"{field} must be a finite non-negative number")
        estimates = []
        for index, step in enumerate(steps, 1):
            if not isinstance(step, dict) or set(step) != {"tool", "arguments"}:
                raise ToolInputError(f"Step {index} requires exactly tool and arguments")
            name, parameters = step["tool"], step["arguments"]
            if not isinstance(name, str) or name not in supported:
                raise ToolInputError(f"Step {index}: tool must be one of the supported Tripo operations")
            if not isinstance(parameters, dict):
                raise ToolInputError(f"Step {index}: arguments must be an object")
            if {"approved_spend", "max_credits", "approved_write", "accept_unknown_cost"} & parameters.keys():
                raise ToolInputError(f"Step {index}: spending controls are not accepted by the offline planner")
            tool = registry.get(name)
            if tool is None:
                raise ToolInputError(f"Step {index}: tool is unavailable in this server")
            unknown = parameters.keys() - tool.input_schema.get("properties", {}).keys()
            if unknown:
                raise ToolInputError(f"Step {index}: unknown arguments: {', '.join(sorted(unknown))}")
            # Explicit false is mandatory even if future handler defaults change.
            if name in local_tools:
                from tripo_studio_mcp.inspection_tools import validate_inspection_arguments
                validate_inspection_arguments(deepcopy(parameters))
                result = {
                    "dry_run": True, "origin": "local", "billing_source": "none",
                    "pricing": {"estimated_credits": 0},
                    "files_inspected": False,
                    "note": "Local metadata inspection costs no credits. File existence and content are not checked during planning.",
                }
            elif name in studio_tools:
                from tripo_studio_mcp.studio_tools import plan_studio_operation
                result = plan_studio_operation(name, deepcopy(parameters))
            else:
                with offline_url_validation():
                    result = tool.handler({**deepcopy(parameters), "approved_spend": False})
            if not isinstance(result, dict) or result.get("dry_run") is not True:
                raise ToolInputError(f"Step {index}: operation did not provide a dry-run estimate")
            estimates.append({"step": index, "tool": name, **result})

        prices = [step["pricing"] for step in estimates if step["tool"] in PAID_TOOLS]
        studio_steps = [step for step in estimates if step["tool"] in studio_tools]
        studio_caps = [step["pricing"].get("reference_cap_credits") for step in studio_steps]
        studio_reference = sum(studio_caps) if all(value is not None for value in studio_caps) else None
        studio_budget_status = "not_requested"
        if studio_budget is not None:
            studio_budget_status = ("cannot_confirm" if studio_reference is None else
                "within_reference_estimate" if studio_reference <= studio_budget else "exceeds_reference_estimate")
        known = [price.get("estimated_credits") for price in prices]
        minima = [price.get("estimated_credits_min", price.get("estimated_credits")) for price in prices]
        maxima = [price.get("estimated_credits_max", price.get("estimated_credits")) for price in prices]
        exact = sum(known) if all(value is not None for value in known) else None
        lower = sum(minima) if all(value is not None for value in minima) else None
        upper = sum(maxima) if all(value is not None for value in maxima) else None
        budget_status = "not_requested"
        if budget is not None:
            if upper is not None and upper <= budget:
                budget_status = "within_local_estimate"
            elif lower is not None and lower > budget:
                budget_status = "exceeds_local_estimate"
            else:
                budget_status = "cannot_confirm"
        api_total = {
            "estimated_credits": exact, "estimated_credits_min": lower, "estimated_credits_max": upper,
            "estimated_usd": _usd(exact), "estimated_usd_min": _usd(lower), "estimated_usd_max": _usd(upper),
            "currency": "USD",
        }
        return {
            "dry_run": True,
            "network_requests": 0,
            "steps": estimates,
            "total": api_total if not studio_steps else None,
            "totals_by_billing_source": {
                "api_credits": api_total,
                "studio_subscription": {
                    "reference_estimate_credits": studio_reference,
                    "actual_charge_upper_bound": None,
                    "currency": "studio_credits",
                    "usd_conversion_available": False,
                    "unknown_operations": [step["tool"] for step in studio_steps
                                           if step["pricing"].get("reference_cap_credits") is None],
                },
            },
            "studio_budget_credits": studio_budget,
            "studio_budget_status": studio_budget_status,
            "budget_credits": budget,
            "budget_status": budget_status,
            "budget_guarantee": "local_estimate_only",
            "note": (
                "API and Studio wallets are separate and are never summed or converted together. "
                "Offline tariff estimate, not a live quote or remote spending limit. "
                "Steps are priced independently; no assets are inspected or produced. "
                "Task references for future steps are placeholders, not an executed pipeline."
            ),
        }

    return ToolDefinition(
        name="tripo_estimate_cost",
        description=(
            "FREE, offline: validate and price 1–32 API, Studio or local inspection operations without executing them. "
            "Returns separate API credits/USD and Studio reference-credit totals, provenance and budget comparisons. "
            "Never uploads, contacts Tripo, reads account credentials or submits tasks. "
            "Use the same arguments as the selected tool, without approval, max_credits or accept_unknown_cost controls."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "steps": {
                    "type": "array", "minItems": 1, "maxItems": 32,
                    "items": {
                        "type": "object",
                        "properties": {
                            "tool": {"type": "string", "enum": list(supported)},
                            "arguments": {"type": "object", "description": "Arguments accepted by the selected tool."},
                        },
                        "required": ["tool", "arguments"], "additionalProperties": False,
                    },
                },
                "budget_credits": {"type": "number", "minimum": 0, "description": "API wallet only."},
                "studio_budget_credits": {"type": "number", "minimum": 0, "description": "Studio reference credits only; not a live quote."},
            },
            "required": ["steps"], "additionalProperties": False,
        },
        handler=estimate,
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
