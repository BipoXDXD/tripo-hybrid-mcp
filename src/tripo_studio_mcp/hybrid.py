"""Explicit routing metadata; a failed API request never changes billing account."""
from __future__ import annotations

from dataclasses import replace
from functools import wraps
from typing import Any

from tripo_studio_mcp.protocol import ToolDefinition, ToolInputError, ToolRegistry


API_EQUIVALENTS = {
    "tripo_text_to_model": "tripo_text_to_3d",
    "tripo_image_to_model": "tripo_image_to_3d",
    "tripo_multiview_to_model": "tripo_multiview_to_3d",
    "tripo_generate_multiview_images": "tripo_image_to_multiview",
    "tripo_texture_model": "tripo_texture",
    "tripo_uv_unwrap": "tripo_smart_uv",
    "tripo_remesh_model": "tripo_decimate",
    "tripo_smart_low_poly_model": "tripo_decimate",
    "tripo_segment_model": "tripo_segment",
    "tripo_complete_model": "tripo_mesh_complete",
    "tripo_rig_model": "tripo_rig",
}


def label_api_tool(tool: ToolDefinition) -> ToolDefinition:
    """Keep the existing API contract, with additive provider/billing identity."""
    @wraps(tool.handler)
    def run(args: dict[str, Any]) -> Any:
        result = tool.handler(args)
        if isinstance(result, dict):
            return {**result, "origin": "api", "billing_source": "api_credits"}
        return result
    return replace(tool, handler=run, description="[API account] " + tool.description)


def build_routes_tool(registry: ToolRegistry, *, studio_enabled: bool) -> ToolDefinition:
    def routes(args: dict[str, Any]) -> dict[str, Any]:
        if args:
            raise ToolInputError("tripo_hybrid_routes accepts no arguments")
        studio_names = [name for name in registry.names() if name.startswith("tripo_studio_")]
        return {
            "policy": "api_first_explicit_studio",
            "automatic_provider_fallback": False,
            "local": {
                "billing_source": "none", "credits_consumed": 0,
                "tools": ["tripo_inspect_model"],
                "scope": "Read local GLB metadata and compare aggregate properties; no visual quality score or topology validation.",
            },
            "studio_enabled": studio_enabled,
            "api": {"billing_source": "api_credits", "currency": "USD", "credit_to_usd": "0.01"},
            "studio": {
                "billing_source": "studio_subscription", "currency": "studio_credits",
                "monthly_allowance_is_not_balance": True,
                "balance_query_available": False,
                "usd_conversion_available": False,
                "tools": studio_names,
            },
            "studio_operations_served_by_api": dict(API_EQUIVALENTS),
            "motion_routes": {
                "preset_animation": "tripo_animate",
                "studio_user_generated_motion": "tripo_studio_retarget_model" if studio_enabled else None,
                "custom_result": "Standalone animation clip, not a baked model export.",
            },
            "equivalence_note": (
                "These are functional counterparts, not identical schemas or a guarantee of identical AI output. "
                "API task IDs and Studio asset IDs are separate; use tripo_transfer_to_studio for owned assets."
            ),
            "spending": "Every paid operation defaults to dry-run and requires explicit per-call approval; no account balance grants approval.",
            "studio_authentication": "Use --studio-login for explicit browser OAuth; ordinary tools never start interactive login.",
        }
    return ToolDefinition(
        name="tripo_hybrid_routes",
        description="FREE, offline: inspect API-first routing, separate billing accounts, Studio capabilities and functional API counterparts. Does not check authentication or balances.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        handler=routes,
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
