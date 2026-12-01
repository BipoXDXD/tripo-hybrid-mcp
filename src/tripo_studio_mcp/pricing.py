"""Offline Tripo V3 tariff estimates and local, fail-closed spending checks.

Prices are a dated documentation snapshot, never a live quote or a server-side
spending limit. No function in this module accesses the network or credentials.
"""

from __future__ import annotations

import math
from typing import Any

from tripo_studio_mcp.protocol import ToolInputError

PRICING_VERIFIED_AT = "2026-12-01"
PRICING_URL = "https://developers.tripo3d.ai/en/pricing"
BILLING_URL = "https://developers.tripo3d.ai/en/docs/billing"
# The public pricing page loads this bundle for its H/P/Splat tabs. Its P1
# tariff remains visible there although /en/models/p1 redirects to P2.
PRICING_TAB_SOURCE = "https://developers.tripo3d.ai/assets/PricingPage-C-5Bl84l.js"
_DOCS = "https://developers.tripo3d.ai/en/docs/"
_TEXTURE_TIER_INDEX = {"fast": 1, "standard": 1, "detailed": 2, "extreme": 3}
_V31_ADDONS = {"geometry_quality_detailed": 20, "quad": 5, "smart_low_poly": 10, "generate_parts": 20}
_GENERATION = {"text_to_model", "image_to_model", "multiview_to_model"}
_IMAGE_BASE = {
    "seedream_v4": (5, 5, 5), "seedream_v5": (5, 5, 5), "banana": (5, 5, 5),
    "banana2": (10, 10, 15), "banana_pro": (15, 15, 20),
    "chat_image_2": (10, 10, 15), "chat_image_2.5_flare": (10, 10, 15),
    "chat_image_2.5_sunburst": (10, 10, 15),
}
_IMAGE_HIGH = {"high": (20, 25, 40), "xhigh": (25, 30, 45), "max": (30, 50, 50)}
_CONVERT_DEFAULTS = {
    "quad": False, "face_limit": None, "flatten_bottom": False,
    "flatten_bottom_threshold": 0.01, "texture_size": 4096,
    "texture_format": "JPEG", "pivot_to_center_bottom": False, "scale_factor": 1,
}
_LOCAL_NOTICE = (
    "Dated local tariff estimate, not a live server quote. max_credits is checked "
    "locally before submission and is not sent as a remote spending limit; actual "
    "billing and future tariff changes remain controlled by Tripo."
)


def _usd(credits: int | float | None) -> str | None:
    return None if credits is None else f"{credits / 100:.2f}"


def _result(
    operation: str, model_version: str | None, *, amount: int | None = None,
    minimum: int | None = None, maximum: int | None = None,
    breakdown: dict[str, Any] | None = None, sources: tuple[str, ...] = (),
    assumptions: list[str] | None = None, unknowns: list[str] | None = None,
) -> dict[str, Any]:
    if amount is not None:
        minimum = maximum = amount
    return {
        "operation": operation, "model_version": model_version,
        "pricing_mode": "known_table" if amount is not None else (
            "documented_range" if maximum is not None else "variable_server_billed"
        ),
        "estimated_credits": amount,
        "estimated_credits_min": minimum, "estimated_credits_max": maximum,
        "estimated_usd": _usd(amount),
        "estimated_usd_min": _usd(minimum), "estimated_usd_max": _usd(maximum),
        "currency": "USD", "usd_per_credit": "0.01",
        "pricing_verified_at": PRICING_VERIFIED_AT,
        "sources": list(dict.fromkeys((PRICING_URL, BILLING_URL, *sources))),
        "quote_validity": "snapshot_not_live_quote", "budget_guarantee": "local_estimate_only",
        "notice": _LOCAL_NOTICE,
        "assumptions": assumptions or [], "unknowns": unknowns or [],
        "breakdown": breakdown or {},
    }


def _bool(payload: dict[str, Any], key: str) -> bool | None:
    value = payload.get(key)
    if value is not None and not isinstance(value, bool):
        raise ToolInputError(f"{key} must be a boolean")
    return value


def _texture_tier_index(payload: dict[str, Any]) -> tuple[str, int]:
    texture = _bool(payload, "texture")
    pbr = _bool(payload, "pbr")
    # The documented explicit pbr=true override must not underprice the request.
    if texture is False and pbr is not True:
        return "none", 0
    quality = str(payload.get("texture_quality") or "standard").strip().lower()
    if quality not in _TEXTURE_TIER_INDEX:
        raise ToolInputError("texture_quality must be fast, standard, detailed or extreme")
    return quality, _TEXTURE_TIER_INDEX[quality]


def _delight_note(payload: dict[str, Any], *, texture_operation: bool = False) -> dict[str, Any]:
    explicit = _bool(payload, "delight")
    version = payload.get("model_version", payload.get("model")) if texture_operation else payload.get("texture_version")
    effective = explicit if explicit is not None else version == "v3.5-20260815"
    return {
        "effective": effective, "incremental_credits": None,
        "note": "No separate delight surcharge is published. The estimate uses the documented texture tier; this is not a server quote or proof of a zero incremental charge.",
    }


def _image_size_tiers(payload: dict[str, Any]) -> tuple[tuple[int, ...], str]:
    # The public docs define auto=2K and semantic tiers. They do not publish the
    # billing bucket algorithm for every custom WxH, so those stay a safe range.
    raw = payload.get("size", payload.get("resolution", "2048x2048"))
    size = str(raw).strip().lower()
    named = {"0.5k": 0, "1k": 0, "2k": 1, "4k": 2, "auto": 1,
             "1024x1024": 0, "2048x2048": 1, "3840x2160": 2, "2160x3840": 2}
    if size in named:
        return (named[size],), size
    return (0, 1, 2), size


def estimate_operation_credits(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Estimate a validated operation without submitting jobs or reading accounts.

    estimated_credits is exact within the dated tariff. A documented range keeps
    it null and exposes min/max; unknown tariffs keep max null. Payloads may use
    the MCP's model_version or the API's model field. This is not input validation
    for upstream media, account eligibility or task execution.
    """
    model = str(payload.get("model_version") or payload.get("model") or "")
    assumptions: list[str] = []
    sources: tuple[str, ...] = ()
    breakdown: dict[str, Any] = {}
    amount: int | None = None
    unknowns: list[str] = []

    if operation in _GENERATION:
        model = model or "v3.1-20260211"
        tier_name, tier = _texture_tier_index(payload)
        base: int | None = None
        addons: dict[str, int] = {}
        if model in {"v3.1-20260211", "v3.0-20250812"}:
            base = (10 if operation == "text_to_model" else 20) + tier * 10
            if payload.get("geometry_quality") == "detailed":
                addons["geometry_quality_detailed"] = 20
            for option in ("quad", "smart_low_poly", "generate_parts"):
                if _bool(payload, option) is True:
                    addons[option] = _V31_ADDONS[option]
        elif model == "P2-20260801":
            base = 100 + tier * 10
            sources = ("https://developers.tripo3d.ai/en/models/p2",)
        elif model == "P1-20260311":
            base = (30 if operation == "text_to_model" else 40) + tier * 10
            sources = (PRICING_TAB_SOURCE,)
        else:
            unknowns.append(f"No current generation tariff verified for model {model!r}; retired models are not priced as current models.")
        if base is not None:
            amount = base + sum(addons.values())
        breakdown = {"base": base, "texture_tier": tier_name, "addons": addons}
        if tier:
            breakdown["delight"] = _delight_note(payload)
        if payload.get("texture") is False and payload.get("pbr") is True:
            assumptions.append("Explicit pbr=true forces texture=true upstream; texture is included in this estimate.")
        if payload.get("generate_parts") is True:
            assumptions.append("Generate Parts adds 20 credits to generation; later segmentation/completion/texture tasks are separate operations.")

    elif operation in {"text_to_image", "image_to_image"}:
        model = model or ("seedream_v4" if operation == "text_to_image" else "seedream_v5")
        table = _IMAGE_BASE.get(model)
        quality = str(payload.get("quality") or "low").lower()
        if table is None:
            unknowns.append(f"No active image tariff verified for model {model!r}.")
        elif quality not in {"low", "medium"}:
            if quality in _IMAGE_HIGH and model.startswith("chat_image_2") and not (
                model == "chat_image_2" and quality in {"xhigh", "max"}
            ):
                table = _IMAGE_HIGH[quality]
            else:
                table = None
                unknowns.append(f"No supported tariff for quality={quality!r} on {model!r}.")
        if table is not None:
            tiers, size = _image_size_tiers(payload)
            values = [table[i] for i in tiers]
            breakdown = {"per_image_by_tier": {"1K_or_less": table[0], "2K": table[1], "4K": table[2]}, "size": size, "quality": quality, "unit": "one_output_image"}
            if min(values) != max(values):
                return _result(operation, model, minimum=min(values), maximum=max(values), breakdown=breakdown,
                    sources=(_DOCS + "generation-text-to-image",),
                    assumptions=["Custom pixel dimensions have no published billing-bucket formula; range spans the documented size tiers and cap checks use its maximum."])
            amount = values[0]
        sources = (_DOCS + "generation-text-to-image",)

    elif operation == "texture":
        model = model or "v3.5-20260815"
        # texture=false is a generation flag, not an option of /models/texture.
        tier_name, tier = _texture_tier_index({**payload, "texture": True})
        if model in {"v3.5-20260815", "v3.0-20250812"}:
            amount = (0, 10, 20, 30)[tier]
        else:
            unknowns.append(f"No current texture tariff verified for model {model!r}.")
        breakdown = {"texture_tier": tier_name, "delight": _delight_note(payload, texture_operation=True), "unit": "task"}
        sources = (_DOCS + "models-texture",)

    elif operation == "convert":
        changed = []
        for key, default in _CONVERT_DEFAULTS.items():
            if key in payload and payload[key] is not None:
                value = payload[key]
                if key == "texture_format" and isinstance(value, str):
                    value = value.upper()
                if value != default:
                    changed.append(key)
        amount = 10 if changed else 5
        breakdown = {"tier": "advanced" if changed else "basic", "advanced_triggers": changed, "unit": "task"}
        sources = (_DOCS + "models-convert",)

    elif operation == "decimate":
        model = model or "v3.0"  # MCP default, explicitly submitted to Tripo.
        quad = _bool(payload, "quad") is True
        amount = {"v1.0": 10, "v2.0": 30, "v3.0": 40 if quad else 35}.get(model)
        breakdown = {"topology": "quad" if quad else "triangle", "unit": "task"}
        if _bool(payload, "smart_uv") is True:
            assumptions.append("smart_uv on v3.0 retopology does not change the documented price; standalone Smart UV is a separate 20-credit task.")
        sources = (_DOCS + "mesh-decimate",)

    elif operation == "mesh_complete":
        mode = payload.get("completion_mode", "ai_completion")
        amount = {"ai_completion": 50, "quick_cap": 30}.get(mode)
        breakdown = {"completion_mode": mode, "unit": "task"}
        assumptions.append("The tariff is listed per operation; no per-part multiplier is published. part_names selects which parts this task processes.")
        sources = (_DOCS + "mesh-complete",)

    elif operation == "smart_segment":
        amount = {"image": 85, "model": 55}.get(payload.get("seg_type"))
        breakdown = {"seg_type": payload.get("seg_type"), "unit": "task"}
        sources = (_DOCS + "mesh-smartsegment",)

    elif operation in {"edit_multiview", "retarget"}:
        if operation == "edit_multiview":
            items = payload.get("prompts")
            unit = 5
            sources = (_DOCS + "generation-edit-multiview",)
        else:
            items = payload.get("animations")
            if items is None and isinstance(payload.get("animation"), str) and payload["animation"]:
                items = [payload["animation"]]
            unit = 10
            sources = (_DOCS + "animations-retarget",)
        if isinstance(items, list) and items:
            amount = len(items) * unit
            breakdown = {"unit_credits": unit, "count": len(items), "formula": "unit_credits * count"}
        else:
            unknowns.append("Provide the non-empty edited-view prompts or animation selection to calculate the count.")

    elif operation in {"image_to_splat", "image_to_multiview", "smart_uv", "segment", "rig", "rig_check"}:
        amount, path = {
            "image_to_splat": (30, "generation-image-to-splat"),
            "image_to_multiview": (10, "generation-image-to-multiview"),
            "smart_uv": (20, "mesh-uv"), "segment": (40, "mesh-segment"),
            "rig": (25, "animations-rig"), "rig_check": (0, "animations-prerigcheck"),
        }[operation]
        sources = (_DOCS + path,)
        breakdown = {"unit": "task"}

    if amount is None and not unknowns:
        unknowns.append("No supported tariff was verified for this operation and parameter combination.")
    return _result(operation, model or None, amount=amount, breakdown=breakdown,
                   sources=sources, assumptions=assumptions, unknowns=unknowns)


def _finite_number(value: Any, field: str, *, allow_zero: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolInputError(f"{field} must be a finite {'non-negative' if allow_zero else 'positive'} number")
    try:
        parsed = float(value)
    except (OverflowError, ValueError):
        parsed = math.inf
    if not math.isfinite(parsed) or (parsed < 0 if allow_zero else parsed <= 0):
        raise ToolInputError(f"{field} must be a finite {'non-negative' if allow_zero else 'positive'} number")
    return parsed


def validate_spending_args(*, approved_spend: Any, max_credits: Any) -> tuple[bool, float | None]:
    """Reject booleans, nonfinite numbers and overflow before cap comparisons."""
    if not isinstance(approved_spend, bool):
        raise ToolInputError("approved_spend must be a boolean (true or false)")
    cap = None if max_credits is None else _finite_number(max_credits, "max_credits")
    return approved_spend, cap


def enforce_spending_guard(
    *, endpoint: str, payload: dict[str, Any], pricing: dict[str, Any],
    approved_spend: Any = False, max_credits: Any = None,
) -> dict[str, Any] | None:
    """Require explicit consent and a cap covering the known local upper bound.

    Unknown upper bounds fail closed even with consent. A passing local check
    cannot impose a hard ceiling on a remote API that has no budget parameter.
    """
    approved, cap = validate_spending_args(approved_spend=approved_spend, max_credits=max_credits)
    estimated = pricing.get("estimated_credits")
    maximum = pricing.get("estimated_credits_max", estimated)
    for field in ("estimated_credits", "estimated_credits_min", "estimated_credits_max"):
        if pricing.get(field) is not None:
            _finite_number(pricing[field], field, allow_zero=True)
    minimum = pricing.get("estimated_credits_min")
    if maximum is not None and ((estimated is not None and maximum < estimated) or (minimum is not None and minimum > maximum)):
        raise ToolInputError("Pricing bounds are inconsistent; refusing to check a spending cap")
    if not approved:
        hint = "Dry-run only (no network request or file upload was performed). "
        if maximum is None:
            hint += "No verified cost upper bound is available; paid submission is blocked. A max_credits value cannot constrain unknown remote billing."
        else:
            hint += f"To execute, re-run with approved_spend=true and max_credits>={maximum}. " + _LOCAL_NOTICE
        return {"dry_run": True, "endpoint": endpoint, "payload": payload, "pricing": pricing, "hint": hint}
    if maximum is None:
        raise ToolInputError("No verified cost upper bound is available; cannot safely check max_credits. Paid submission is blocked; max_credits is not a remote spending limit.")
    if cap is None:
        raise ToolInputError(f"max_credits is required when approved_spend=true (estimated upper bound={maximum}).")
    if cap < maximum:
        raise ToolInputError(f"Estimated cost upper bound ({maximum} credits) exceeds max_credits ({cap}). Increase max_credits or adjust options.")
    return None


def pricing_catalog_summary() -> dict[str, Any]:
    """Summarize the current snapshot; operation estimates provide full metadata."""
    return {
        "pricing_verified_at": PRICING_VERIFIED_AT,
        "sources": [PRICING_URL, BILLING_URL, PRICING_TAB_SOURCE],
        "currency": "USD", "usd_per_credit": "0.01", "notice": _LOCAL_NOTICE,
        "v3.1-20260211": {
            "text_to_model": {"none": 10, "fast_or_standard": 20, "detailed": 30, "extreme": 40},
            "image_to_model": {"none": 20, "fast_or_standard": 30, "detailed": 40, "extreme": 50},
            "multiview_to_model": {"none": 20, "fast_or_standard": 30, "detailed": 40, "extreme": 50},
            "addons": dict(_V31_ADDONS),
        },
        "v3.0-20250812": "Uses the same H Series tariff as v3.1.",
        "P1-20260311": {"text_to_model": [30, 40, 50, 60], "image_to_model": [40, 50, 60, 70], "multiview_to_model": [40, 50, 60, 70]},
        "P2-20260801": {operation: {"none": 100, "fast_or_standard": 110, "detailed": 120, "extreme": 130} for operation in sorted(_GENERATION)},
        "texture": {"fast": 10, "standard": 10, "detailed": 20, "extreme": 30},
        "convert": {"basic": 5, "advanced": 10, "advanced_nondefault_fields": list(_CONVERT_DEFAULTS)},
        "decimate": {"v1.0": 10, "v2.0": 30, "v3.0_triangle": 35, "v3.0_quad": 40, "v3.0_smart_uv_addon": 0},
        "smart_uv": 20, "segment": 40, "mesh_complete": {"ai_completion": 50, "quick_cap": 30},
        "smart_segment": {"image": 85, "model": 55}, "rig": 25, "rig_check": 0,
        "retarget_per_animation": 10, "image_to_splat": 30, "image_to_multiview": 10,
        "edit_multiview_per_image": 5,
        "image_generation_base_by_1k_2k_4k": dict(_IMAGE_BASE),
        "chat_image_quality_by_1k_2k_4k": dict(_IMAGE_HIGH),
        "delight": "No separate surcharge published; estimates use texture tiers without asserting zero incremental billing.",
        "unknown_tariffs": "estimated_credits_max=null; paid submission blocked until a current upper bound can be checked.",
    }
