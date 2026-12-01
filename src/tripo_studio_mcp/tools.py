"""All 28 MCP tools for Tripo Studio MCP (12 free + 16 paid dry-run-by-default)."""

from __future__ import annotations

from dataclasses import replace
from functools import wraps
from pathlib import Path
import re
import time
from typing import Any, Callable
import urllib.parse

from tripo_studio_mcp.client import TripoClient
from tripo_studio_mcp.job_store import JobStore
from tripo_studio_mcp.pricing import (
    enforce_spending_guard,
    estimate_operation_credits,
    pricing_catalog_summary,
)
from tripo_studio_mcp.protocol import ToolDefinition, ToolError, ToolInputError
from tripo_studio_mcp.security import download_https_file, offline_url_validation, safe_filename_stem, validate_https_url
from tripo_studio_mcp.validators import (
    CONVERT_FORMATS,
    DEFAULT_3D_MODEL,
    DEFAULT_DECIMATE_MODEL,
    DEFAULT_IMAGE_TO_IMAGE_MODEL,
    DEFAULT_RIG_MODEL,
    DEFAULT_SEGMENT_MODEL,
    DEFAULT_TEXT_TO_IMAGE_MODEL,
    DEFAULT_TEXTURE_MODEL,
    IMAGE_2D_MODELS,
    MAX_DIRECT_MODEL_UPLOAD_BYTES,
    MAX_IMAGE_UPLOAD_BYTES,
    MAX_PRESIGN_MODEL_UPLOAD_BYTES,
    MODEL_3D_ALIASES,
    NON_TERMINAL_STATUSES,
    TERMINAL_STATUSES,
    build_convert_payload,
    build_decimate_payload,
    build_edit_multiview_payload,
    build_generate_image_payload,
    build_image_to_model_payload,
    build_image_to_multiview_payload,
    build_image_to_splat_payload,
    build_mesh_complete_payload,
    build_multiview_to_model_payload,
    build_retarget_payload,
    build_rig_check_payload,
    build_rig_payload,
    build_segment_payload,
    build_smart_segment_payload,
    build_smart_uv_payload,
    build_text_to_model_payload,
    build_texture_payload,
    optional_bool,
    optional_float,
    optional_int,
    require_non_empty_str,
    validate_input_ref,
    validate_task_list_ids,
)

_SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,8}$")

_INPUT_REF_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "Reference with exactly one of: file_token, url (https), task_id, or local file_path.",
    "properties": {
        "file_token": {"type": "string"},
        "url": {"type": "string"},
        "task_id": {"type": "string"},
        "file_path": {"type": "string"},
    },
    "additionalProperties": False,
}

_TEXTURE_IMAGE_REF_SCHEMA: dict[str, Any] = {
    "anyOf": [
        {"type": "string", "minLength": 1, "description": "Uploaded file token or public HTTPS image URL."},
        {
            "type": "object",
            "properties": {key: {"type": "string"} for key in ("file_token", "url", "file_path")},
            "minProperties": 1,
            "maxProperties": 1,
            "additionalProperties": False,
        },
    ],
}
_VIEW_IMAGE_REF_SCHEMA: dict[str, Any] = {
    "anyOf": [
        *_TEXTURE_IMAGE_REF_SCHEMA["anyOf"],
        {
            "type": "object", "required": ["object"],
            "properties": {"object": {
                "type": "object", "required": ["bucket", "key"],
                "properties": {"bucket": {"type": "string"}, "key": {"type": "string"}},
                "additionalProperties": False,
            }},
            "additionalProperties": False,
        },
    ],
}
_VIEW_ITEM_SCHEMA: dict[str, Any] = {
    "anyOf": [
        *_VIEW_IMAGE_REF_SCHEMA["anyOf"],
        {"type": "null"},
        {"type": "string", "maxLength": 0},
        {"type": "object", "maxProperties": 0},
        {
            "type": "object", "minProperties": 1, "maxProperties": 1,
            "properties": {view: _VIEW_IMAGE_REF_SCHEMA for view in ("front", "left", "back", "right")},
            "additionalProperties": False,
        },
    ],
}

_SPENDING_SCHEMA_PROPS: dict[str, Any] = {
    "approved_spend": {
        "type": "boolean",
        "default": False,
        "description": "Defaults to false (dry-run, zero network calls or uploads). Set true to execute and spend credits.",
    },
    "max_credits": {
        "type": "number",
        "description": "Local credit limit (>0), required to cover the estimated upper bound when approved_spend=true. Unknown bounds block submission. Not a server-enforced billing cap.",
    },
}

_COMMON_3D_PROPS: dict[str, Any] = {
    "model_version": {
        "type": "string",
        "default": DEFAULT_3D_MODEL,
        "description": "3D model or alias: v3.1-20260211 (default), P2-20260801 (p2), P1-20260311 (p1), v3.0-20250812 (v3.0). Legacy v2.5 retired on 2026-12-01.",
    },
    "texture": {"type": "boolean", "description": "Generate textures (default true)."},
    "pbr": {"type": "boolean", "description": "Generate PBR materials (default true)."},
    "texture_quality": {
        "type": "string",
        "enum": ["fast", "standard", "detailed", "extreme"],
        "description": "Fast/standard, detailed (HD), or extreme (8K). Fast runs on texture v3.5, including the v3.0 compatibility route.",
    },
    "texture_version": {"type": "string", "description": "Independent texture version: v3.5-20260815 or v3.0-20250812 (runs as v3.5). Omitted: v3.5 with delight=false."},
    "delight": {"type": "boolean", "description": "Remove baked-in lighting before texturing. Default false if texture_version is omitted or v3.0; true if v3.5 is explicit. Explicit value wins."},
    "texture_alignment": {"type": "string", "enum": ["original_image", "geometry"]},
    "geometry_quality": {"type": "string", "enum": ["standard", "detailed"]},
    "face_limit": {"type": "integer", "minimum": 1},
    "quad": {"type": "boolean"},
    "smart_low_poly": {"type": "boolean"},
    "generate_parts": {"type": "boolean", "description": "Requires texture=false and pbr=false; incompatible with quad=true or smart_low_poly=true."},
    "auto_size": {"type": "boolean"},
    "export_uv": {"type": "boolean"},
    "export_orientation": {"type": "string", "enum": ["+x", "-x", "+y", "-y"], "description": "Generation forward axis. Leave unset when planning post-processing; convert orientation at the last step."},
    "orientation": {"type": "string", "enum": ["default", "align_image"]},
    "model_seed": {"type": "integer", "minimum": 0},
    "texture_seed": {"type": "integer", "minimum": 0},
    "image_seed": {"type": "integer", "minimum": 0},
    "compress": {"type": "string", "enum": ["geometry"]},
}


def _resolve_ref_upload(ref: dict[str, Any], client: TripoClient, *, kind: str) -> dict[str, Any]:
    if "file_path" not in ref:
        return dict(ref)
    uploaded = client.upload_image(ref["file_path"]) if kind == "image" else client.upload_model(ref["file_path"])
    token = uploaded.get("file_token")
    if not isinstance(token, str) or not token:
        raise ToolError("Upload succeeded but did not return a file_token")
    return {"file_token": token}


def _resolve_view_uploads(values: list[Any], client: TripoClient, *, kind: str) -> list[Any]:
    result = []
    for item in values:
        if isinstance(item, dict) and len(item) == 1 and set(item) <= {"front", "left", "back", "right"}:
            view, ref = next(iter(item.items()))
            result.append({view: _resolve_ref_upload(ref, client, kind="image") if isinstance(ref, dict) else ref})
        elif isinstance(item, dict) and item:
            result.append(_resolve_ref_upload(item, client, kind=kind))
        else:
            result.append(item)
    return result


def _resolve_payload_uploads(
    payload: dict[str, Any],
    client: TripoClient,
    *,
    primary_kind: str,
) -> dict[str, Any]:
    resolved = dict(payload)
    if isinstance(resolved.get("input"), dict):
        resolved["input"] = _resolve_ref_upload(resolved["input"], client, kind=primary_kind)
    if isinstance(resolved.get("inputs"), list):
        resolved["inputs"] = _resolve_view_uploads(resolved["inputs"], client, kind=primary_kind)
    if isinstance(resolved.get("ref_image"), dict):
        resolved["ref_image"] = _resolve_ref_upload(resolved["ref_image"], client, kind="image")
    if isinstance(resolved.get("texture_prompt"), dict):
        tp = dict(resolved["texture_prompt"])
        for img_key in ("image", "style_image"):
            if isinstance(tp.get(img_key), dict):
                tp[img_key] = _resolve_ref_upload(tp[img_key], client, kind="image")
        if isinstance(tp.get("images"), list):
            tp["images"] = _resolve_view_uploads(tp["images"], client, kind="image")
        resolved["texture_prompt"] = tp
    return resolved


def _extract_task_id(data: Any) -> str | None:
    if isinstance(data, dict):
        tid = data.get("task_id")
        if isinstance(tid, str) and tid.strip():
            return tid.strip()
    return None


def _extract_output_urls(task_data: Any) -> dict[str, str]:
    """Extract downloadable HTTPS URLs from a Tripo task status payload."""
    if not isinstance(task_data, dict):
        return {}
    urls: dict[str, str] = {}

    def _collect(prefix: str, obj: Any) -> None:
        if isinstance(obj, str) and obj.startswith("https://"):
            urls[prefix or "asset"] = obj
        elif isinstance(obj, dict):
            if isinstance(obj.get("url"), str) and obj["url"].startswith("https://"):
                urls[prefix or "asset"] = obj["url"]
            for k, v in obj.items():
                if k == "url" and isinstance(v, str) and v.startswith("https://"):
                    continue
                next_key = f"{prefix}_{k}" if prefix else str(k)
                _collect(next_key, v)
        elif isinstance(obj, list):
            for idx, item in enumerate(obj):
                next_key = f"{prefix}_{idx}" if prefix else f"item_{idx}"
                _collect(next_key, item)

    for container_key in ("output", "result"):
        container = task_data.get(container_key)
        if isinstance(container, dict):
            _collect("", container)
    return urls


def _infer_extension(url: str, output_key: str) -> str:
    path_str = urllib.parse.urlsplit(url).path
    ext = Path(path_str).suffix.lower()
    if ext and _SAFE_EXT_RE.match(ext):
        return ext
    key_lower = output_key.lower()
    if "image" in key_lower or "preview" in key_lower or "render" in key_lower:
        return ".png"
    if "fbx" in key_lower:
        return ".fbx"
    if "obj" in key_lower:
        return ".obj"
    if "stl" in key_lower:
        return ".stl"
    if "usdz" in key_lower:
        return ".usdz"
    if "3mf" in key_lower:
        return ".3mf"
    if "splat" in key_lower or "ply" in key_lower:
        return ".ply"
    if "model" in key_lower or "mesh" in key_lower:
        return ".glb"
    return ".bin"


def build_tools(
    client: TripoClient,
    job_store: JobStore,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> list[ToolDefinition]:
    """Create and return all 28 Tripo Studio MCP tool definitions."""

    def _run_paid_operation(
        *,
        tool_name: str,
        operation: str,
        endpoint: str,
        payload: dict[str, Any],
        args: dict[str, Any],
        primary_kind: str = "image",
    ) -> dict[str, Any]:
        pricing = estimate_operation_credits(operation, payload)
        dry_run = enforce_spending_guard(
            endpoint=endpoint,
            payload=payload,
            pricing=pricing,
            approved_spend=args.get("approved_spend", False),
            max_credits=args.get("max_credits"),
        )
        if dry_run is not None:
            from .wire import to_wire_payload
            try:
                dry_run["wire_payload"] = to_wire_payload(endpoint, payload)
            except ToolInputError:
                # Dry runs never upload a local file just to obtain its token.
                dry_run["wire_payload"] = None
                dry_run["wire_payload_pending_upload"] = True
            return dry_run

        resolved_payload = _resolve_payload_uploads(payload, client, primary_kind=primary_kind)
        data = client.post_operation(endpoint, resolved_payload)
        task_id = _extract_task_id(data)
        if task_id:
            job_store.record_submission(
                task_id=task_id,
                tool=tool_name,
                endpoint=endpoint,
                payload=resolved_payload,
                pricing=pricing,
                status="queued",
            )
        return {
            "dry_run": False,
            "endpoint": endpoint,
            "pricing": pricing,
            "task_id": task_id,
            "data": data,
        }

    # =========================================================================
    # FREE TOOLS (12)
    # =========================================================================

    def handle_plan(args: dict[str, Any]) -> dict[str, Any]:
        op = args.get("operation")
        estimate = None
        if op is not None:
            op_name = require_non_empty_str(op, "operation").lower()
            sample_payload: dict[str, Any] = {}
            if args.get("model_version") is not None:
                if op_name in {"text_to_model", "image_to_model", "multiview_to_model"}:
                    from tripo_studio_mcp.validators import normalize_3d_model_version

                    sample_payload["model_version"] = normalize_3d_model_version(args["model_version"])
                else:
                    sample_payload["model_version"] = require_non_empty_str(args["model_version"], "model_version")
            elif op_name in {"text_to_model", "image_to_model", "multiview_to_model"}:
                sample_payload["model_version"] = DEFAULT_3D_MODEL
            for key in ("texture", "pbr", "quad", "smart_low_poly", "generate_parts", "delight"):
                val = optional_bool(args.get(key), key)
                if val is not None:
                    sample_payload[key] = val
            if args.get("texture_quality") is not None:
                sample_payload["texture_quality"] = require_non_empty_str(
                    args["texture_quality"], "texture_quality"
                ).lower()
            if args.get("geometry_quality") is not None:
                sample_payload["geometry_quality"] = require_non_empty_str(
                    args["geometry_quality"], "geometry_quality"
                ).lower()
            if args.get("texture_version") is not None:
                from tripo_studio_mcp.validators import normalize_texture_model_version
                sample_payload["texture_version"] = normalize_texture_model_version(args["texture_version"], field="texture_version")
            estimate = estimate_operation_credits(op_name, sample_payload)

        return {
            "region": client.config.region,
            "base_url": client.config.base_url,
            "defaults": {
                "3d_model": DEFAULT_3D_MODEL,
                "text_to_image_model": DEFAULT_TEXT_TO_IMAGE_MODEL,
                "image_to_image_model": DEFAULT_IMAGE_TO_IMAGE_MODEL,
                "texture_model": DEFAULT_TEXTURE_MODEL,
                "delight_when_texture_version_omitted": False,
                "delight_when_v35_explicit": True,
                "decimate_model": DEFAULT_DECIMATE_MODEL,
                "segment_model": DEFAULT_SEGMENT_MODEL,
                "rig_model": DEFAULT_RIG_MODEL,
            },
            "models": {
                "3d_wire_models": sorted(set(MODEL_3D_ALIASES.values())),
                "2d_models": sorted(IMAGE_2D_MODELS),
                "convert_formats": sorted(CONVERT_FORMATS),
            },
            "upload_limits_bytes": {
                "image_direct_max": MAX_IMAGE_UPLOAD_BYTES,
                "model_direct_max": MAX_DIRECT_MODEL_UPLOAD_BYTES,
                "model_presign_max": MAX_PRESIGN_MODEL_UPLOAD_BYTES,
            },
            "pricing_tables": pricing_catalog_summary(),
            "estimate": estimate,
            "spending_guard": (
                "All 16 paid tools default to dry-run (approved_spend=false) with zero network/upload side effects."
            ),
        }

    def handle_balance(_args: dict[str, Any]) -> Any:
        return {"endpoint": "/v3/account/balance", "data": client.get_balance()}

    def handle_usage(_args: dict[str, Any]) -> Any:
        return {"endpoint": "/v3/account/usage", "data": client.get_usage()}

    def handle_upload_image(args: dict[str, Any]) -> dict[str, Any]:
        file_path = require_non_empty_str(args.get("file_path"), "file_path")
        return client.upload_image(file_path)

    def handle_upload_model(args: dict[str, Any]) -> dict[str, Any]:
        file_path = require_non_empty_str(args.get("file_path"), "file_path")
        return client.upload_model(file_path)

    def handle_import_model(args: dict[str, Any]) -> dict[str, Any]:
        ref = validate_input_ref(
            args.get("input"),
            field="input",
            kind="model",
            allow_file_token=True,
            allow_url=True,
            allow_task_id=False,
            allow_file_path=True,
        )
        resolved_ref = _resolve_ref_upload(ref, client, kind="model")
        data = client.post_operation("/v3/models/import", {"input": resolved_ref})
        task_id = _extract_task_id(data)
        if task_id:
            job_store.record_submission(
                task_id=task_id,
                tool="tripo_import_model",
                endpoint="/v3/models/import",
                payload={"input": resolved_ref},
                pricing={"pricing_mode": "free", "estimated_credits": 0},
                status="queued",
            )
        return {"endpoint": "/v3/models/import", "task_id": task_id, "data": data}

    def handle_task_status(args: dict[str, Any]) -> dict[str, Any]:
        task_id = require_non_empty_str(args.get("task_id"), "task_id")
        step = optional_bool(args.get("step"), "step") or False
        data = client.get_task(task_id, step=step)
        status = data.get("status") if isinstance(data, dict) else None
        task_type = data.get("type") if isinstance(data, dict) else None
        out_urls = _extract_output_urls(data)
        if isinstance(status, str):
            job_store.update_task(
                task_id,
                status=status,
                task_type=task_type if isinstance(task_type, str) else None,
                output_keys=list(out_urls.keys()) if out_urls else None,
            )
        return {
            "task_id": task_id,
            "status": status,
            "is_terminal": status in TERMINAL_STATUSES,
            "output_keys": sorted(out_urls.keys()),
            "data": data,
        }

    def handle_task_wait(args: dict[str, Any]) -> dict[str, Any]:
        task_id = require_non_empty_str(args.get("task_id"), "task_id")
        step = optional_bool(args.get("step"), "step") or False
        poll_interval = optional_float(args.get("poll_interval_s"), "poll_interval_s", min_value=0.1, max_value=60.0)
        if poll_interval is None:
            poll_interval = client.config.poll_interval_s
        timeout_s = optional_float(args.get("timeout_s"), "timeout_s", min_value=0.1, max_value=3600.0)
        if timeout_s is None:
            timeout_s = client.config.poll_timeout_s

        deadline = monotonic_fn() + timeout_s
        polls = 0
        while True:
            polls += 1
            data = client.get_task(task_id, step=step)
            status = data.get("status") if isinstance(data, dict) else None
            task_type = data.get("type") if isinstance(data, dict) else None
            out_urls = _extract_output_urls(data)
            if isinstance(status, str):
                job_store.update_task(
                    task_id,
                    status=status,
                    task_type=task_type if isinstance(task_type, str) else None,
                    output_keys=list(out_urls.keys()) if out_urls else None,
                )
            if status in TERMINAL_STATUSES:
                return {
                    "task_id": task_id,
                    "status": status,
                    "is_terminal": True,
                    "timed_out": False,
                    "polls": polls,
                    "output_keys": sorted(out_urls.keys()),
                    "data": data,
                }
            if status is not None and status not in NON_TERMINAL_STATUSES:
                # Unknown non-standard status; avoid infinite loop
                return {
                    "task_id": task_id,
                    "status": status,
                    "is_terminal": False,
                    "timed_out": False,
                    "polls": polls,
                    "output_keys": sorted(out_urls.keys()),
                    "data": data,
                }
            remaining = deadline - monotonic_fn()
            if remaining <= 0:
                return {
                    "task_id": task_id,
                    "status": status,
                    "is_terminal": False,
                    "timed_out": True,
                    "polls": polls,
                    "output_keys": sorted(out_urls.keys()),
                    "data": data,
                }
            sleep_fn(min(poll_interval, remaining))

    def handle_task_list(args: dict[str, Any]) -> dict[str, Any]:
        task_ids = validate_task_list_ids(args.get("task_ids"))
        data = client.list_tasks(task_ids)
        return {"count": len(task_ids), "data": data}

    def handle_recent_jobs(args: dict[str, Any]) -> dict[str, Any]:
        limit = optional_int(args.get("limit"), "limit", min_value=1, max_value=200) or 20
        tool_filter = args.get("tool")
        if tool_filter is not None:
            tool_filter = require_non_empty_str(tool_filter, "tool")
        status_filter = args.get("status")
        if status_filter is not None:
            status_filter = require_non_empty_str(status_filter, "status")
        jobs = job_store.list_recent(limit=limit, tool=tool_filter, status=status_filter)
        return {"count": len(jobs), "store_path": str(job_store.path), "jobs": jobs}

    def handle_rig_check(args: dict[str, Any]) -> dict[str, Any]:
        payload = build_rig_check_payload(args)
        resolved_payload = _resolve_payload_uploads(payload, client, primary_kind="model")
        data = client.post_operation("/v3/animations/rig-check", resolved_payload)
        task_id = _extract_task_id(data)
        if task_id:
            job_store.record_submission(
                task_id=task_id,
                tool="tripo_rig_check",
                endpoint="/v3/animations/rig-check",
                payload=resolved_payload,
                pricing={"pricing_mode": "free", "estimated_credits": 0},
                status="queued",
            )
        return {"endpoint": "/v3/animations/rig-check", "task_id": task_id, "data": data}

    def handle_download(args: dict[str, Any]) -> dict[str, Any]:
        task_id = args.get("task_id")
        direct_url = args.get("url")
        if task_id is None and direct_url is None:
            raise ToolInputError("Provide either 'task_id' or 'url' to download")
        if task_id is not None and direct_url is not None:
            raise ToolInputError("Provide either 'task_id' or 'url', not both")

        raw_out_dir = args.get("output_dir")
        out_dir = Path(require_non_empty_str(raw_out_dir, "output_dir")).expanduser() if raw_out_dir is not None else client.config.output_dir
        raw_filename = args.get("filename")
        base_stem = safe_filename_stem(require_non_empty_str(raw_filename, "filename")) if raw_filename is not None else None

        if direct_url is not None:
            validated_url = validate_https_url(require_non_empty_str(direct_url, "url"))
            ext = _infer_extension(validated_url, "asset")
            stem = base_stem or safe_filename_stem(Path(urllib.parse.urlsplit(validated_url).path).stem, fallback="tripo_asset")
            dest = out_dir / f"{stem}{ext}"
            saved = download_https_file(validated_url, dest, max_bytes=client.config.max_download_bytes)
            return {
                "downloaded": [{"key": "url", "path": str(saved), "size_bytes": saved.stat().st_size}],
                "output_dir": str(out_dir),
            }

        tid = require_non_empty_str(task_id, "task_id")
        task_data = client.get_task(tid)
        status = task_data.get("status") if isinstance(task_data, dict) else None
        if status != "success":
            raise ToolError(f"Task {tid!r} is not ready for download (status={status!r})")

        available = _extract_output_urls(task_data)
        if not available:
            raise ToolError(f"Task {tid!r} completed but exposed no downloadable HTTPS URLs")

        raw_key = args.get("output_key")
        if raw_key is not None:
            req_key = require_non_empty_str(raw_key, "output_key")
            if req_key == "all":
                selected = available
            elif req_key in available:
                selected = {req_key: available[req_key]}
            else:
                raise ToolInputError(
                    f"output_key {req_key!r} not found in task outputs; available: {', '.join(sorted(available))}"
                )
        else:
            selected = available

        stem_prefix = base_stem or safe_filename_stem(tid, fallback="tripo_task")
        downloaded: list[dict[str, Any]] = []
        for key, asset_url in sorted(selected.items()):
            safe_key = safe_filename_stem(key, fallback="asset")
            ext = _infer_extension(asset_url, key)
            filename = f"{stem_prefix}{ext}" if len(selected) == 1 and base_stem else f"{stem_prefix}_{safe_key}{ext}"
            dest = out_dir / filename
            saved = download_https_file(asset_url, dest, max_bytes=client.config.max_download_bytes)
            downloaded.append({"key": key, "path": str(saved), "size_bytes": saved.stat().st_size})

        job_store.update_task(
            tid,
            status="success",
            output_keys=list(available.keys()),
            downloaded_files=[item["path"] for item in downloaded],
        )
        return {
            "task_id": tid,
            "output_dir": str(out_dir),
            "downloaded": downloaded,
        }

    # =========================================================================
    # PAID TOOLS (16) — ALL DRY-RUN BY DEFAULT (approved_spend=False)
    # =========================================================================

    def handle_text_to_3d(args: dict[str, Any]) -> dict[str, Any]:
        payload = build_text_to_model_payload(args)
        return _run_paid_operation(
            tool_name="tripo_text_to_3d",
            operation="text_to_model",
            endpoint="/v3/generation/text-to-model",
            payload=payload,
            args=args,
            primary_kind="image",
        )

    def handle_image_to_3d(args: dict[str, Any]) -> dict[str, Any]:
        payload = build_image_to_model_payload(args)
        return _run_paid_operation(
            tool_name="tripo_image_to_3d",
            operation="image_to_model",
            endpoint="/v3/generation/image-to-model",
            payload=payload,
            args=args,
            primary_kind="image",
        )

    def handle_multiview_to_3d(args: dict[str, Any]) -> dict[str, Any]:
        payload = build_multiview_to_model_payload(args)
        return _run_paid_operation(
            tool_name="tripo_multiview_to_3d",
            operation="multiview_to_model",
            endpoint="/v3/generation/multiview-to-model",
            payload=payload,
            args=args,
            primary_kind="image",
        )

    def handle_image_to_splat(args: dict[str, Any]) -> dict[str, Any]:
        payload = build_image_to_splat_payload(args)
        return _run_paid_operation(
            tool_name="tripo_image_to_splat",
            operation="image_to_splat",
            endpoint="/v3/generation/image-to-splat",
            payload=payload,
            args=args,
            primary_kind="image",
        )

    def handle_generate_image(args: dict[str, Any]) -> dict[str, Any]:
        endpoint, mode, payload = build_generate_image_payload(args)
        return _run_paid_operation(
            tool_name="tripo_generate_image",
            operation=mode,
            endpoint=endpoint,
            payload=payload,
            args=args,
            primary_kind="image",
        )

    def handle_image_to_multiview(args: dict[str, Any]) -> dict[str, Any]:
        payload = build_image_to_multiview_payload(args)
        return _run_paid_operation(
            tool_name="tripo_image_to_multiview",
            operation="image_to_multiview",
            endpoint="/v3/generation/image-to-multiview",
            payload=payload,
            args=args,
            primary_kind="image",
        )

    def handle_edit_multiview(args: dict[str, Any]) -> dict[str, Any]:
        payload = build_edit_multiview_payload(args)
        return _run_paid_operation(
            tool_name="tripo_edit_multiview",
            operation="edit_multiview",
            endpoint="/v3/generation/edit-multiview",
            payload=payload,
            args=args,
            primary_kind="image",
        )

    def handle_texture(args: dict[str, Any]) -> dict[str, Any]:
        payload = build_texture_payload(args)
        return _run_paid_operation(
            tool_name="tripo_texture",
            operation="texture",
            endpoint="/v3/models/texture",
            payload=payload,
            args=args,
            primary_kind="model",
        )

    def handle_convert(args: dict[str, Any]) -> dict[str, Any]:
        payload = build_convert_payload(args)
        return _run_paid_operation(
            tool_name="tripo_convert",
            operation="convert",
            endpoint="/v3/models/convert",
            payload=payload,
            args=args,
            primary_kind="model",
        )

    def handle_decimate(args: dict[str, Any]) -> dict[str, Any]:
        payload = build_decimate_payload(args)
        return _run_paid_operation(
            tool_name="tripo_decimate",
            operation="decimate",
            endpoint="/v3/mesh/decimate",
            payload=payload,
            args=args,
            primary_kind="model",
        )

    def handle_smart_uv(args: dict[str, Any]) -> dict[str, Any]:
        payload = build_smart_uv_payload(args)
        return _run_paid_operation(
            tool_name="tripo_smart_uv",
            operation="smart_uv",
            endpoint="/v3/mesh/uv",
            payload=payload,
            args=args,
            primary_kind="model",
        )

    def handle_segment(args: dict[str, Any]) -> dict[str, Any]:
        payload = build_segment_payload(args)
        return _run_paid_operation(
            tool_name="tripo_segment",
            operation="segment",
            endpoint="/v3/mesh/segment",
            payload=payload,
            args=args,
            primary_kind="model",
        )

    def handle_mesh_complete(args: dict[str, Any]) -> dict[str, Any]:
        payload = build_mesh_complete_payload(args)
        return _run_paid_operation(
            tool_name="tripo_mesh_complete",
            operation="mesh_complete",
            endpoint="/v3/mesh/complete",
            payload=payload,
            args=args,
            primary_kind="model",
        )

    def handle_smart_segment(args: dict[str, Any]) -> dict[str, Any]:
        payload = build_smart_segment_payload(args)
        seg_type = payload["seg_type"]
        return _run_paid_operation(
            tool_name="tripo_smart_segment",
            operation="smart_segment",
            endpoint="/v3/mesh/smartsegment",
            payload=payload,
            args=args,
            primary_kind="model" if seg_type == "model" else "image",
        )

    def handle_rig(args: dict[str, Any]) -> dict[str, Any]:
        payload = build_rig_payload(args)
        return _run_paid_operation(
            tool_name="tripo_rig",
            operation="rig",
            endpoint="/v3/animations/rig",
            payload=payload,
            args=args,
            primary_kind="model",
        )

    def handle_animate(args: dict[str, Any]) -> dict[str, Any]:
        payload = build_retarget_payload(args)
        return _run_paid_operation(
            tool_name="tripo_animate",
            operation="retarget",
            endpoint="/v3/animations/retarget",
            payload=payload,
            args=args,
            primary_kind="model",
        )

    tool_definitions = [
        # --- Free tools (12) ---
        ToolDefinition(
            name="tripo_plan",
            description="Offline planner & pricing catalog (0 credits, no network). Lists Tripo V3 models, limits, and optional local credit estimates.",
            input_schema={
                "type": "object",
                "properties": {
                    "operation": {
                        "type": "string",
                        "description": "Optional operation to estimate (e.g. text_to_model, image_to_model, multiview_to_model).",
                    },
                    "model_version": {"type": "string"},
                    "texture": {"type": "boolean"},
                    "pbr": {"type": "boolean"},
                    "texture_version": _COMMON_3D_PROPS["texture_version"],
                    "delight": _COMMON_3D_PROPS["delight"],
                    "texture_quality": {"type": "string", "enum": ["fast", "standard", "detailed", "extreme"]},
                    "geometry_quality": {"type": "string", "enum": ["standard", "detailed"]},
                    "quad": {"type": "boolean"},
                    "smart_low_poly": {"type": "boolean"},
                    "generate_parts": {"type": "boolean"},
                },
                "additionalProperties": False,
            },
            handler=handle_plan,
        ),
        ToolDefinition(
            name="tripo_balance",
            description="Query current Tripo V3 account credit balance (GET /v3/account/balance, free).",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=handle_balance,
        ),
        ToolDefinition(
            name="tripo_usage",
            description="Query Tripo V3 account usage history (GET /v3/account/usage, free).",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=handle_usage,
        ),
        ToolDefinition(
            name="tripo_upload_image",
            description="Upload a local image (PNG/JPG/WEBP, <=20MB) via POST /v3/files and return a file_token (free).",
            input_schema={
                "type": "object",
                "required": ["file_path"],
                "properties": {"file_path": {"type": "string"}},
                "additionalProperties": False,
            },
            handler=handle_upload_image,
        ),
        ToolDefinition(
            name="tripo_upload_model",
            description="Upload a local 3D model (<=60MB direct via POST /v3/files; .gltf or >60MB up to 150MB via presigned PUT without Authorization) (free).",
            input_schema={
                "type": "object",
                "required": ["file_path"],
                "properties": {"file_path": {"type": "string"}},
                "additionalProperties": False,
            },
            handler=handle_upload_model,
        ),
        ToolDefinition(
            name="tripo_import_model",
            description="Import a 3D model into Tripo V3 (POST /v3/models/import, free). Accepts file_token, https url, or local file_path.",
            input_schema={
                "type": "object",
                "required": ["input"],
                "properties": {"input": _INPUT_REF_SCHEMA},
                "additionalProperties": False,
            },
            handler=handle_import_model,
        ),
        ToolDefinition(
            name="tripo_task_status",
            description="Check status of a Tripo V3 task (GET /v3/tasks/{task_id}, optional ?step=1, free).",
            input_schema={
                "type": "object",
                "required": ["task_id"],
                "properties": {
                    "task_id": {"type": "string"},
                    "step": {"type": "boolean", "default": False},
                },
                "additionalProperties": False,
            },
            handler=handle_task_status,
        ),
        ToolDefinition(
            name="tripo_task_wait",
            description="Poll GET /v3/tasks/{task_id} until terminal status (success/failed/cancelled/banned/expired) or timeout (free).",
            input_schema={
                "type": "object",
                "required": ["task_id"],
                "properties": {
                    "task_id": {"type": "string"},
                    "step": {"type": "boolean", "default": False},
                    "poll_interval_s": {"type": "number", "minimum": 0.1, "maximum": 60},
                    "timeout_s": {"type": "number", "minimum": 0.1, "maximum": 3600},
                },
                "additionalProperties": False,
            },
            handler=handle_task_wait,
        ),
        ToolDefinition(
            name="tripo_task_list",
            description="Batch-query up to 100 Tripo V3 task IDs (POST /v3/tasks/list, free).",
            input_schema={
                "type": "object",
                "required": ["task_ids"],
                "properties": {
                    "task_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "maxItems": 100,
                    },
                },
                "additionalProperties": False,
            },
            handler=handle_task_list,
        ),
        ToolDefinition(
            name="tripo_recent_jobs",
            description="List locally recorded Tripo V3 tasks from the local job history store (0 credits, offline).",
            input_schema={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
                    "tool": {"type": "string"},
                    "status": {"type": "string"},
                },
                "additionalProperties": False,
            },
            handler=handle_recent_jobs,
        ),
        ToolDefinition(
            name="tripo_rig_check",
            description="Check whether a 3D model is eligible for rigging (POST /v3/animations/rig-check, free).",
            input_schema={
                "type": "object",
                "required": ["input"],
                "properties": {"input": _INPUT_REF_SCHEMA},
                "additionalProperties": False,
            },
            handler=handle_rig_check,
        ),
        ToolDefinition(
            name="tripo_download",
            description="Download finished task outputs or a validated public HTTPS asset URL safely with SSRF checks and atomic writes (free).",
            input_schema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "url": {"type": "string"},
                    "output_key": {"type": "string", "description": "Specific output key or 'all'."},
                    "output_dir": {"type": "string"},
                    "filename": {"type": "string", "description": "Sanitized filename stem override."},
                },
                "additionalProperties": False,
            },
            handler=handle_download,
        ),
        # --- Paid tools (16, dry-run by default) ---
        ToolDefinition(
            name="tripo_text_to_3d",
            description="Generate a 3D model from text (POST /v3/generation/text-to-model). Paid; dry-run by default unless approved_spend=true.",
            input_schema={
                "type": "object",
                "required": ["prompt"],
                "properties": {
                    "prompt": {"type": "string"},
                    "negative_prompt": {"type": "string"},
                    **_COMMON_3D_PROPS,
                    **_SPENDING_SCHEMA_PROPS,
                },
                "additionalProperties": False,
            },
            handler=handle_text_to_3d,
        ),
        ToolDefinition(
            name="tripo_image_to_3d",
            description="Generate a 3D model from a single image (POST /v3/generation/image-to-model). Paid; dry-run by default unless approved_spend=true.",
            input_schema={
                "type": "object",
                "required": ["input"],
                "properties": {
                    "input": _INPUT_REF_SCHEMA,
                    "enable_image_autofix": {"type": "boolean", "default": False, "description": "Optimize a low-resolution or low-quality image before 3D generation."},
                    **_COMMON_3D_PROPS,
                    **_SPENDING_SCHEMA_PROPS,
                },
                "additionalProperties": False,
            },
            handler=handle_image_to_3d,
        ),
        ToolDefinition(
            name="tripo_multiview_to_3d",
            description="Generate a 3D model from 2-4 multiview images [front, left?, back?, right?] or [{task_id}] (POST /v3/generation/multiview-to-model). Paid; dry-run by default.",
            input_schema={
                "type": "object",
                "properties": {
                    "inputs": {
                        "type": "array",
                        "items": {"anyOf": [_VIEW_ITEM_SCHEMA, {"type": "object", "required": ["task_id"], "properties": {"task_id": {"type": "string"}}, "additionalProperties": False}]},
                        "minItems": 1, "maxItems": 4,
                        "description": "Either [{task_id}], view-key objects (front required, >=2 views), or 2-4 positional token/URL/reference slots [front,left,back,right]; use null or {} for gaps.",
                    },
                    "multiview_task_id": {"type": "string"},
                    "front": _INPUT_REF_SCHEMA,
                    "left": _INPUT_REF_SCHEMA,
                    "back": _INPUT_REF_SCHEMA,
                    "right": _INPUT_REF_SCHEMA,
                    **_COMMON_3D_PROPS,
                    **_SPENDING_SCHEMA_PROPS,
                },
                "additionalProperties": False,
            },
            handler=handle_multiview_to_3d,
        ),
        ToolDefinition(
            name="tripo_image_to_splat",
            description="Generate a 3D Gaussian Splat from an image (POST /v3/generation/image-to-splat). Paid; dry-run by default.",
            input_schema={
                "type": "object",
                "required": ["input"],
                "properties": {
                    "input": _INPUT_REF_SCHEMA,
                    "model_seed": {"type": "integer", "minimum": 0},
                    **_SPENDING_SCHEMA_PROPS,
                },
                "additionalProperties": False,
            },
            handler=handle_image_to_splat,
        ),
        ToolDefinition(
            name="tripo_generate_image",
            description="Generate 2D images via POST /v3/generation/text-to-image (default seedream_v4) or POST /v3/generation/image-to-image (default seedream_v5 when input/inputs provided). Paid; dry-run by default.",
            input_schema={
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "Required for text-to-image and when no image editing template is selected."},
                    "mode": {"type": "string", "enum": ["auto", "text_to_image", "image_to_image"], "default": "auto"},
                    "model": {"type": "string"},
                    "input": _INPUT_REF_SCHEMA,
                    "inputs": {"type": "array", "items": _INPUT_REF_SCHEMA},
                    "negative_prompt": {"type": "string"},
                    "output_format": {"type": "string", "enum": ["png", "jpg", "jpeg", "webp"]},
                    "background": {"type": "string", "enum": ["auto", "opaque", "transparent"]},
                    "aspect_ratio": {"type": "string"},
                    "resolution": {"type": "string", "description": "Legacy alias for size; sent to V3 as size. Must match size if both are supplied."},
                    "size": {"type": "string", "description": "Output size (model-specific semantic tier such as 2K or WIDTHxHEIGHT pixels); default 2048x2048."},
                    "quality": {"type": "string", "enum": ["low", "medium", "high", "xhigh", "max"], "description": "Chat image models only; default low. chat_image_2 supports low/medium/high; chat_image_2.5_flare and sunburst also support xhigh/max. auto is unsupported. Higher tiers cost more."},
                    "template": {"type": "string", "enum": ["t_pose", "character_completion", "3d_enhance", "variants", "figure"], "description": "Image-to-image editing template. Makes prompt optional."},
                    "t_pose": {"type": "boolean", "description": "Legacy alias: true becomes template=t_pose; false is omitted. Requires image-to-image references."},
                    "seed": {"type": "integer", "minimum": 0},
                    **_SPENDING_SCHEMA_PROPS,
                },
                "additionalProperties": False,
            },
            handler=handle_generate_image,
        ),
        ToolDefinition(
            name="tripo_image_to_multiview",
            description="Generate a 4-view turnaround sheet from a single image (POST /v3/generation/image-to-multiview). Paid; dry-run by default.",
            input_schema={
                "type": "object",
                "required": ["input"],
                "properties": {
                    "input": _INPUT_REF_SCHEMA,
                    **_SPENDING_SCHEMA_PROPS,
                },
                "additionalProperties": False,
            },
            handler=handle_image_to_multiview,
        ),
        ToolDefinition(
            name="tripo_edit_multiview",
            description="Edit 1-4 specific views (front/left/back/right) of a multiview sheet (POST /v3/generation/edit-multiview). Paid; dry-run by default.",
            input_schema={
                "type": "object",
                "required": ["input", "prompts"],
                "properties": {
                    "input": _INPUT_REF_SCHEMA,
                    "prompts": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 4,
                        "items": {
                            "type": "object",
                            "required": ["view", "prompt"],
                            "properties": {
                                "view": {"type": "string", "enum": ["front", "left", "back", "right"]},
                                "prompt": {"type": "string"},
                            },
                            "additionalProperties": False,
                        },
                    },
                    **_SPENDING_SCHEMA_PROPS,
                },
                "additionalProperties": False,
            },
            handler=handle_edit_multiview,
        ),
        ToolDefinition(
            name="tripo_texture",
            description="Generate or regenerate PBR textures for a 3D model (POST /v3/models/texture). Paid; dry-run by default.",
            input_schema={
                "type": "object",
                "required": ["input"],
                "properties": {
                    "input": _INPUT_REF_SCHEMA,
                    "model_version": {"type": "string", "default": DEFAULT_TEXTURE_MODEL},
                    "pbr": {"type": "boolean"},
                    "bake": {"type": "boolean"},
                    "delight": {"type": "boolean", "description": "Remove baked-in lighting. Default false if model_version omitted or v3.0, true if v3.5 is explicit. Explicit value wins."},
                    "compress": {"type": "string", "enum": ["geometry"]},
                    "texture_quality": {"type": "string", "enum": ["fast", "standard", "detailed", "extreme"]},
                    "texture_alignment": {"type": "string", "enum": ["original_image", "geometry"]},
                    "texture_seed": {"type": "integer", "minimum": 0},
                    "part_names": {"type": "array", "items": {"type": "string"}},
                    "texture_prompt": {
                        "type": "object",
                        "description": "Exactly one of text, image or images. style_image may accompany text only. Multiview needs front and >=2 views; positional mode has exactly 4 slots.",
                        "properties": {
                            "text": {"type": "string"},
                            "image": _TEXTURE_IMAGE_REF_SCHEMA,
                            "style_image": _TEXTURE_IMAGE_REF_SCHEMA,
                            "images": {"type": "array", "minItems": 2, "maxItems": 4, "items": _VIEW_ITEM_SCHEMA},
                        },
                        "additionalProperties": False,
                    },
                    **_SPENDING_SCHEMA_PROPS,
                },
                "additionalProperties": False,
            },
            handler=handle_texture,
        ),
        ToolDefinition(
            name="tripo_convert",
            description="Convert a 3D model to GLTF, USDZ, FBX, OBJ, STL, or 3MF (POST /v3/models/convert). Paid; dry-run by default.",
            input_schema={
                "type": "object",
                "required": ["input", "format"],
                "properties": {
                    "input": _INPUT_REF_SCHEMA,
                    "format": {"type": "string", "enum": ["GLTF", "USDZ", "FBX", "OBJ", "STL", "3MF"]},
                    "fbx_preset": {"type": "string", "enum": ["blender", "mixamo", "3dsmax", "bake_scale"]},
                    "texture_packaging": {"type": "string", "enum": ["embedded", "zip"], "description": "FBX only. Embedded textures or ZIP with a companion .fbm folder."},
                    "quad": {"type": "boolean"},
                    "force_symmetry": {"type": "boolean"},
                    "face_limit": {"type": "integer", "minimum": 1},
                    "flatten_bottom": {"type": "boolean"},
                    "flatten_bottom_threshold": {"type": "number", "minimum": 0},
                    "texture_size": {"type": "integer", "minimum": 128, "maximum": 8192},
                    "texture_format": {"type": "string"},
                    "pivot_to_center_bottom": {"type": "boolean"},
                    "scale_factor": {"type": "number", "exclusiveMinimum": 0},
                    "with_animation": {"type": "boolean"},
                    "animate_in_place": {"type": "boolean"},
                    "pack_uv": {"type": "boolean"},
                    "bake": {"type": "boolean"},
                    "part_names": {"type": "array", "items": {"type": "string"}},
                    "export_vertex_colors": {"type": "boolean"},
                    "export_orientation": {"type": "string"},
                    **_SPENDING_SCHEMA_PROPS,
                },
                "additionalProperties": False,
            },
            handler=handle_convert,
        ),
        ToolDefinition(
            name="tripo_decimate",
            description="Decimate/retopologize a 3D mesh (POST /v3/mesh/decimate; v3.0/v2.0/v1.0). Paid; dry-run by default.",
            input_schema={
                "type": "object",
                "required": ["input"],
                "properties": {
                    "input": _INPUT_REF_SCHEMA,
                    "model_version": {"type": "string", "default": DEFAULT_DECIMATE_MODEL},
                    "face_limit": {"type": "integer", "minimum": 1},
                    "quad": {"type": "boolean"},
                    "bake": {"type": "boolean"},
                    "smart_uv": {"type": "boolean"},
                    "part_names": {"type": "array", "items": {"type": "string"}},
                    **_SPENDING_SCHEMA_PROPS,
                },
                "additionalProperties": False,
            },
            handler=handle_decimate,
        ),
        ToolDefinition(
            name="tripo_smart_uv",
            description="Generate clean smart UV unwrapping for a 3D mesh (POST /v3/mesh/uv). Paid; dry-run by default.",
            input_schema={
                "type": "object",
                "required": ["input"],
                "properties": {
                    "input": _INPUT_REF_SCHEMA,
                    "model_version": {"type": "string"},
                    **_SPENDING_SCHEMA_PROPS,
                },
                "additionalProperties": False,
            },
            handler=handle_smart_uv,
        ),
        ToolDefinition(
            name="tripo_segment",
            description="Segment a 3D model into semantic parts (POST /v3/mesh/segment). Paid; dry-run by default.",
            input_schema={
                "type": "object",
                "required": ["input"],
                "properties": {
                    "input": _INPUT_REF_SCHEMA,
                    "model_version": {"type": "string", "default": DEFAULT_SEGMENT_MODEL},
                    "segmentation_granularity": {"type": "string", "enum": ["simple", "balanced", "detailed"], "description": "Default balanced. Ignored when ref_image is supplied."},
                    "split_by_connectivity": {"type": "boolean", "description": "Default true. Ignored when ref_image is supplied."},
                    "ref_image": {**_TEXTURE_IMAGE_REF_SCHEMA, "description": "Optional semantic segmentation mask; token, HTTPS URL or local image. Overrides granularity and connectivity options."},
                    **_SPENDING_SCHEMA_PROPS,
                },
                "additionalProperties": False,
            },
            handler=handle_segment,
        ),
        ToolDefinition(
            name="tripo_mesh_complete",
            description="Complete/cap segmented mesh parts from a segmentation task_id (POST /v3/mesh/complete). Paid; dry-run by default.",
            input_schema={
                "type": "object",
                "required": ["input"],
                "properties": {
                    "input": {
                        "type": "object",
                        "required": ["task_id"],
                        "properties": {"task_id": {"type": "string"}},
                        "additionalProperties": False,
                    },
                    "completion_mode": {
                        "type": "string",
                        "enum": ["ai_completion", "quick_cap"],
                        "default": "ai_completion",
                    },
                    "part_names": {"type": "array", "items": {"type": "string"}},
                    **_SPENDING_SCHEMA_PROPS,
                },
                "additionalProperties": False,
            },
            handler=handle_mesh_complete,
        ),
        ToolDefinition(
            name="tripo_smart_segment",
            description="Smart-segment a model or image (POST /v3/mesh/smartsegment). Accepts token/URL/local file or a successful task owned by the same API key; model inputs must be GLB. Paid; dry-run by default.",
            input_schema={
                "type": "object",
                "required": ["input", "seg_type"],
                "properties": {
                    "input": {
                        "type": "object",
                        "properties": {
                            "file_token": {"type": "string"},
                            "task_id": {"type": "string"},
                            "url": {"type": "string"},
                            "file_path": {"type": "string"},
                        },
                        "additionalProperties": False,
                    },
                    "seg_type": {"type": "string", "enum": ["model", "image"]},
                    "granularity": {"type": "string", "enum": ["coarse", "medium", "fine"], "default": "medium"},
                    "hint": {"type": "string", "description": "Text identifying parts to segment."},
                    "transform": {
                        "type": "array",
                        "items": {"type": "number"},
                        "minItems": 16,
                        "maxItems": 16,
                        "description": "16-float 4x4 transform matrix (required when seg_type='model').",
                    },
                    **_SPENDING_SCHEMA_PROPS,
                },
                "additionalProperties": False,
            },
            handler=handle_smart_segment,
        ),
        ToolDefinition(
            name="tripo_rig",
            description="Auto-rig a 3D character or creature (POST /v3/animations/rig). Paid; dry-run by default.",
            input_schema={
                "type": "object",
                "required": ["input"],
                "properties": {
                    "input": _INPUT_REF_SCHEMA,
                    "model_version": {"type": "string", "default": DEFAULT_RIG_MODEL},
                    "rig_type": {
                        "type": "string",
                        "enum": ["biped", "quadruped", "hexapod", "octopod", "avian", "serpentine", "aquatic", "others"],
                    },
                    "spec": {"type": "string", "enum": ["mixamo", "tripo", "actorcore", "unity", "unreal", "vrm"], "description": "Biped skeleton convention; actorcore/unity/unreal/vrm use v3.0 (including v2.5 biped compatibility)."},
                    "out_format": {"type": "string", "enum": ["glb", "fbx"], "default": "glb"},
                    **_SPENDING_SCHEMA_PROPS,
                },
                "additionalProperties": False,
            },
            handler=handle_rig,
        ),
        ToolDefinition(
            name="tripo_animate",
            description="Retarget 1-5 animations onto a rigged model task_id (POST /v3/animations/retarget). Paid; dry-run by default.",
            input_schema={
                "type": "object",
                "required": ["input"],
                "properties": {
                    "input": {
                        "type": "object",
                        "required": ["task_id"],
                        "properties": {"task_id": {"type": "string"}},
                        "additionalProperties": False,
                    },
                    "animation": {"type": "string"},
                    "animations": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "maxItems": 5,
                    },
                    "out_format": {"type": "string", "enum": ["glb", "fbx"], "default": "glb"},
                    "animate_in_place": {"type": "boolean"},
                    "export_with_geometry": {"type": "boolean"},
                    "bake_animation": {"type": "boolean", "description": "Deprecated compatibility parameter; ignored by the V3 API."},
                    **_SPENDING_SCHEMA_PROPS,
                },
                "additionalProperties": False,
            },
            handler=handle_animate,
        ),
    ]

    def wrap_paid(handler: Callable[[dict[str, Any]], Any]) -> Callable[[dict[str, Any]], Any]:
        @wraps(handler)
        def checked(args: dict[str, Any]) -> Any:
            if args.get("approved_spend") is True:
                return handler(args)
            with offline_url_validation():
                result = handler(args)
            if isinstance(result, dict) and result.get("dry_run") is True:
                result["url_validation"] = "syntax_and_literal_ips_only; DNS deferred until approved execution"
            return result
        return checked

    return [
        replace(tool, handler=wrap_paid(tool.handler))
        if "approved_spend" in tool.input_schema.get("properties", {}) else tool
        for tool in tool_definitions
    ]
