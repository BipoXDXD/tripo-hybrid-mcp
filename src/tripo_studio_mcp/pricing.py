"""Local credit estimation and spending guards for Tripo V3 paid operations."""

from __future__ import annotations

import math
from typing import Any

from tripo_studio_mcp.protocol import ToolInputError

# Known fixed credit tiers indexed by texture tier:
# 0: none (texture=False), 1: fast/standard, 2: detailed, 3: extreme
_V31_TEXT_TO_MODEL = (10, 20, 30, 40)
_V31_IMAGE_OR_MV_TO_MODEL = (20, 30, 40, 50)
_P2_GENERATION = (100, 110, 120, 130)

_V31_ADDONS: dict[str, int] = {
    "geometry_quality_detailed": 20,
    "quad": 5,
    "smart_low_poly": 10,
    "generate_parts": 20,
}

_TEXTURE_TIER_INDEX: dict[str, int] = {
    "none": 0,
    "fast": 1,
    "standard": 1,
    "detailed": 2,
    "extreme": 3,
}


def _texture_tier_index(payload: dict[str, Any]) -> tuple[str, int]:
    if payload.get("texture") is False:
        return ("none", 0)
    quality = str(payload.get("texture_quality") or "standard").strip().lower()
    idx = _TEXTURE_TIER_INDEX.get(quality, 1)
    return (quality if quality in _TEXTURE_TIER_INDEX else "standard", idx)


def estimate_operation_credits(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Estimate credit cost for a Tripo V3 operation using known local pricing tables.

    Returns a dictionary containing:
      - estimated_credits: int | None
      - pricing_mode: "known_table" | "variable_server_billed"
      - breakdown: dict[str, Any]
    """
    model_version = str(payload.get("model_version") or "")

    if operation in {"text_to_model", "image_to_model", "multiview_to_model"}:
        tier_name, tier_idx = _texture_tier_index(payload)

        if model_version == "v3.1-20260211":
            table = _V31_TEXT_TO_MODEL if operation == "text_to_model" else _V31_IMAGE_OR_MV_TO_MODEL
            base = table[tier_idx]
            addons: dict[str, int] = {}
            if payload.get("geometry_quality") == "detailed":
                addons["geometry_quality_detailed"] = _V31_ADDONS["geometry_quality_detailed"]
            if payload.get("quad") is True:
                addons["quad"] = _V31_ADDONS["quad"]
            if payload.get("smart_low_poly") is True:
                addons["smart_low_poly"] = _V31_ADDONS["smart_low_poly"]
            if payload.get("generate_parts") is True:
                addons["generate_parts"] = _V31_ADDONS["generate_parts"]
            total = base + sum(addons.values())
            return {
                "operation": operation,
                "model_version": model_version,
                "pricing_mode": "known_table",
                "estimated_credits": total,
                "breakdown": {
                    "base": base,
                    "texture_tier": tier_name,
                    "addons": addons,
                },
            }

        if model_version == "P2-20260801":
            base = _P2_GENERATION[tier_idx]
            return {
                "operation": operation,
                "model_version": model_version,
                "pricing_mode": "known_table",
                "estimated_credits": base,
                "breakdown": {
                    "base": base,
                    "texture_tier": tier_name,
                    "addons": {},
                },
            }

    return {
        "operation": operation,
        "model_version": model_version or None,
        "pricing_mode": "variable_server_billed",
        "estimated_credits": None,
        "breakdown": {
            "note": "Exact credits are billed server-side by Tripo V3 for this operation/model.",
        },
    }


def validate_spending_args(
    *,
    approved_spend: Any,
    max_credits: Any,
) -> tuple[bool, float | None]:
    """Validate approved_spend and max_credits types and bounds."""
    if not isinstance(approved_spend, bool):
        raise ToolInputError("approved_spend must be a boolean (true or false)")

    parsed_max: float | None = None
    if max_credits is not None:
        if isinstance(max_credits, bool) or not isinstance(max_credits, (int, float)):
            raise ToolInputError("max_credits must be a finite positive number")
        value = float(max_credits)
        if not math.isfinite(value) or value <= 0:
            raise ToolInputError("max_credits must be a finite positive number")
        parsed_max = value

    return approved_spend, parsed_max


def enforce_spending_guard(
    *,
    endpoint: str,
    payload: dict[str, Any],
    pricing: dict[str, Any],
    approved_spend: Any = False,
    max_credits: Any = None,
) -> dict[str, Any] | None:
    """Enforce dry-run-by-default and max_credits caps on paid operations.

    Returns a dry-run dictionary if approved_spend is False, or None if execution is approved.
    Raises ToolInputError if spending constraints fail.
    """
    approved, cap = validate_spending_args(approved_spend=approved_spend, max_credits=max_credits)
    estimated = pricing.get("estimated_credits")

    if not approved:
        if estimated is not None:
            hint = (
                "Dry-run only (no network request or file upload was performed). "
                f"To execute, re-run with approved_spend=true and max_credits>={estimated}."
            )
        else:
            hint = (
                "Dry-run only (no network request or file upload was performed). "
                "This operation uses variable server-side billing; re-run with approved_spend=true "
                "(and optionally max_credits>0) to execute."
            )
        return {
            "dry_run": True,
            "endpoint": endpoint,
            "payload": payload,
            "pricing": pricing,
            "hint": hint,
        }

    if estimated is not None:
        if cap is None:
            raise ToolInputError(
                f"max_credits is required when approved_spend=true for known-cost operations "
                f"(estimated_credits={estimated})."
            )
        if cap < estimated:
            raise ToolInputError(
                f"Estimated cost ({estimated} credits) exceeds max_credits ({cap}). "
                "Increase max_credits or adjust generation options."
            )

    return None


def pricing_catalog_summary() -> dict[str, Any]:
    """Return human- and agent-readable summary of local pricing tables."""
    return {
        "v3.1-20260211": {
            "text_to_model": {"none": 10, "fast_or_standard": 20, "detailed": 30, "extreme": 40},
            "image_to_model": {"none": 20, "fast_or_standard": 30, "detailed": 40, "extreme": 50},
            "multiview_to_model": {"none": 20, "fast_or_standard": 30, "detailed": 40, "extreme": 50},
            "addons": dict(_V31_ADDONS),
        },
        "P2-20260801": {
            "text_to_model": {"none": 100, "fast_or_standard": 110, "detailed": 120, "extreme": 130},
            "image_to_model": {"none": 100, "fast_or_standard": 110, "detailed": 120, "extreme": 130},
            "multiview_to_model": {"none": 100, "fast_or_standard": 110, "detailed": 120, "extreme": 130},
        },
        "other_paid_operations": "variable_server_billed (estimated_credits=null; requires approved_spend=true)",
    }
