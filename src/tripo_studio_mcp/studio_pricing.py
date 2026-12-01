"""Offline Studio subscription rules, independent from OpenAPI credit pricing.

These are feature references, never account quotes or server-enforced budgets.
In particular, the motion reference has no published billing unit, and the 8K
texture-upscale row requires confirmation of the applicable total and plan.
"""

from __future__ import annotations

from typing import Any

STUDIO_PRICING_SOURCE = (
    "https://github.com/Tripo-Developer/Tripo-Studio-MCP/blob/main/"
    "skills/tripo-studio-mcp/references/credit-rules.md"
)
STUDIO_PRICING_VERIFIED_AT = "2026-12-01"

STUDIO_TOOL_OPERATIONS = (
    "cancel_model_task", "copy_model", "generate_pbr", "texture_upscale",
    "split_image", "upscale_image", "text_to_motion", "list_motion_presets",
    "list_motion_assets", "get_motion_asset", "list_model_assets",
    "get_model_asset", "list_image_assets", "get_image_asset",
    "list_model_exports", "get_model_export", "list_model_tasks",
    "list_active_model_tasks", "get_model_task_progress",
    "get_model_task_by_idempotency_key", "get_image_task_by_idempotency_key",
    "create_image_upload_grant", "create_model_upload_grant", "import_model",
    "export_model", "get_model_task", "get_image_task", "retarget_model",
)
STUDIO_PAID_OPERATIONS = frozenset({
    "generate_pbr", "texture_upscale", "upscale_image", "text_to_motion",
    "retarget_model",
})
STUDIO_FREE_MUTATIONS = frozenset({
    "cancel_model_task", "copy_model", "split_image", "create_image_upload_grant",
    "create_model_upload_grant", "import_model", "export_model",
})


def studio_operation(name: str) -> str:
    """Normalize an explicitly Studio-qualified name or a bare operation."""
    for prefix in ("tripo_studio_", "tripo_"):
        if name.startswith(prefix):
            return name[len(prefix):]
    return name


def get_studio_pricing(name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return a reference policy without network calls or account assumptions.

    ``reference_cap_credits`` can validate only a *local reference* limit. It
    deliberately is not named an actual-charge upper bound. A missing value
    requires explicit unknown-cost consent before a paid request can be sent.
    """
    operation = studio_operation(name)
    args = args or {}
    assumptions = [
        "Studio subscription credits are separate from OpenAPI credits; no USD conversion applies.",
        "Reference rules do not verify balance, membership, quota, account charges, or enforce a remote spending cap.",
        "MCP cannot query or use remaining trial allowances.",
    ]
    result: dict[str, Any] = {
        "operation": operation,
        "origin": "studio",
        "billing_source": "studio_subscription",
        "currency": "studio_credits",
        "reference_credits": None,
        "reference_cap_credits": None,
        "upper_bound_credits": None,
        "cost_status": "unknown",
        "billing_unit": None,
        "source_url": STUDIO_PRICING_SOURCE,
        "verified_at": STUDIO_PRICING_VERIFIED_AT,
        "assumptions": assumptions,
    }
    if operation == "generate_pbr":
        result.update(reference_credits=5, reference_cap_credits=5, cost_status="reference")
        assumptions.append("PBR is a distinct feature rule, not the price of a larger workflow.")
    elif operation == "retarget_model":
        result.update(reference_credits=10, reference_cap_credits=10,
                      cost_status="reference", billing_unit="per_task")
        assumptions.append("Motion retarget is a 10-credit per-task reference; actual account charges and plan terms remain unverified.")
        assumptions.append("This Studio route accepts only an owned user-generated motion asset UUID and an already rigged Studio model. Use API tripo_animate for presets.")
    elif operation == "upscale_image":
        result.update(reference_credits=10, reference_cap_credits=10,
                      cost_status="reference", billing_unit="per_image")
        assumptions.append("Basic is unavailable; Advanced eligibility must be checked in Studio.")
    elif operation == "texture_upscale":
        result["reference_credits"] = 10
        assumptions.append("Member feature; the reference has an 8K-only-Max note. Account eligibility is unverified.")
        if args.get("texture_quality") == "detailed":
            result.update(reference_cap_credits=10, cost_status="reference")
        else:
            assumptions.append("Applicable 8K option and total need Studio confirmation; no bounded cost is asserted.")
    elif operation == "text_to_motion":
        result["reference_credits"] = 20
        assumptions.append("Motion generation has a 20-credit feature reference with no specified per-request, per-segment, or duration billing unit.")
    elif operation in STUDIO_FREE_MUTATIONS:
        result.update(reference_credits=0, reference_cap_credits=0,
                      cost_status="non_credit", upper_bound_credits=0)
        if operation == "export_model":
            assumptions.append("Own-model export consumes plan export quota and can require membership; remaining quota is unknown.")
        elif operation == "split_image":
            assumptions.append("Image split is a member feature and is unavailable on Basic.")
        elif operation == "cancel_model_task":
            assumptions.append("Cancellation does not create a task and does not establish a refund or final charge for the original task.")
        elif operation.startswith("create_"):
            assumptions.append("Creating an upload grant does not submit generation or upload the file.")
        elif operation == "copy_model":
            assumptions.append("The connected tool describes a free shallow copy of an owned model.")
        else:
            assumptions.append("Model import is non-credit; storage and asset eligibility still apply.")
    elif operation in STUDIO_TOOL_OPERATIONS:
        result.update(reference_credits=0, reference_cap_credits=0,
                      upper_bound_credits=0, cost_status="read_only")
    else:
        assumptions.append("No documented Studio rule is available for this operation; absence is not a zero-credit price.")
    return result
