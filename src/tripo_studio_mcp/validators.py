"""Strict local validators and wire-format normalizers for the Tripo V3 OpenAPI."""

from __future__ import annotations

import math
from pathlib import Path
import re
from typing import Any

from tripo_studio_mcp.protocol import ToolInputError
from tripo_studio_mcp.security import validate_https_url

# File size limits (bytes)
MAX_IMAGE_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_DIRECT_MODEL_UPLOAD_BYTES = 60 * 1024 * 1024
MAX_PRESIGN_MODEL_UPLOAD_BYTES = 150 * 1024 * 1024

ALLOWED_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
ALLOWED_MODEL_EXTENSIONS = frozenset({".glb", ".gltf", ".fbx", ".obj", ".stl", ".usdz", ".ply", ".3mf"})

# Task statuses
NON_TERMINAL_STATUSES = frozenset({"queued", "running"})
TERMINAL_STATUSES = frozenset({"success", "failed", "cancelled", "banned", "expired"})
MAX_TASK_LIST_IDS = 100

# 3D generation models and aliases
DEFAULT_3D_MODEL = "v3.1-20260211"
MODEL_3D_ALIASES: dict[str, str] = {
    "p2-20260801": "P2-20260801",
    "tripo-p2": "P2-20260801",
    "p2": "P2-20260801",
    "p2.0": "P2-20260801",
    "v3.1-20260211": "v3.1-20260211",
    "tripo-v3.1": "v3.1-20260211",
    "v3.1": "v3.1-20260211",
    "h3.1": "v3.1-20260211",
    "p1-20260311": "P1-20260311",
    "tripo-p1": "P1-20260311",
    "p1": "P1-20260311",
    "p1.0": "P1-20260311",
    "v3.0-20250812": "v3.0-20250812",
    "tripo-v3.0": "v3.0-20250812",
    "v3.0": "v3.0-20250812",
}
TEXTURE_QUALITIES = frozenset({"fast", "standard", "detailed", "extreme"})
GEOMETRY_QUALITIES = frozenset({"standard", "detailed"})
TEXTURE_ALIGNMENTS = frozenset({"original_image", "geometry"})
ORIENTATIONS = frozenset({"default", "align_image"})
EXPORT_ORIENTATIONS = frozenset({"+x", "-x", "+y", "-y"})

# 2D generation models and aliases
DEFAULT_TEXT_TO_IMAGE_MODEL = "seedream_v4"
DEFAULT_IMAGE_TO_IMAGE_MODEL = "seedream_v5"
IMAGE_2D_MODELS = frozenset(
    {
        "seedream_v4",
        "seedream_v5",
        "banana",
        "banana_pro",
        "banana2",
        "chat_image_2",
        "chat_image_2.5_flare",
        "chat_image_2.5_sunburst",
    }
)
IMAGE_2D_ALIASES: dict[str, str] = {
    **{m: m for m in IMAGE_2D_MODELS},
    "gemini-2.5-flash": "banana",
    "gemini-3-pro": "banana_pro",
    "gemini-3.1-flash": "banana2",
}
IMAGE_OUTPUT_FORMATS = frozenset({"png", "jpg", "jpeg", "webp"})
IMAGE_BACKGROUNDS = frozenset({"auto", "opaque", "transparent"})
IMAGE_EDIT_TEMPLATES = frozenset({"t_pose", "character_completion", "3d_enhance", "variants", "figure"})
MULTIVIEW_VIEWS = ("front", "left", "back", "right")
MULTIVIEW_VIEW_SET = frozenset(MULTIVIEW_VIEWS)

# Texture models
DEFAULT_TEXTURE_MODEL = "v3.5-20260815"
TEXTURE_MODEL_ALIASES: dict[str, str] = {
    "v3.5-20260815": "v3.5-20260815",
    "v3.5": "v3.5-20260815",
    "tripo-v3.5": "v3.5-20260815",
    "v3.0-20250812": "v3.0-20250812",
    "v3.0": "v3.0-20250812",
}

# Convert options
CONVERT_FORMATS = frozenset({"GLTF", "USDZ", "FBX", "OBJ", "STL", "3MF"})
FBX_PRESETS = frozenset({"blender", "mixamo", "3dsmax", "bake_scale"})

# Decimate models
DEFAULT_DECIMATE_MODEL = "v3.0"
DECIMATE_MODEL_ALIASES: dict[str, str] = {
    "v3.0": "v3.0",
    "v3": "v3.0",
    "v2.0": "v2.0",
    "v2": "v2.0",
    "v1.0": "v1.0",
    "v1": "v1.0",
}

# Segment models & completion modes
DEFAULT_SEGMENT_MODEL = "v2.0-20260430"
SEGMENT_MODEL_ALIASES: dict[str, str] = {
    "v2.0-20260430": "v2.0-20260430",
    "v2.0": "v2.0-20260430",
    "v2": "v2.0-20260430",
}
SEGMENT_GRANULARITIES = frozenset({"simple", "balanced", "detailed"})
COMPLETION_MODES = frozenset({"ai_completion", "quick_cap"})
SMART_SEGMENT_TYPES = frozenset({"model", "image"})
SMART_SEGMENT_GRANULARITIES = frozenset({"coarse", "medium", "fine"})

# Rigging & animation
DEFAULT_RIG_MODEL = "v3.0-20260909"
RIG_MODEL_ALIASES: dict[str, str] = {
    "v3.0-20260909": "v3.0-20260909",
    "v3.0": "v3.0-20260909",
    "v3": "v3.0-20260909",
    "v2.5-20260210": "v2.5-20260210",
    "v2.5": "v2.5-20260210",
    "v1.0-20240301": "v1.0-20240301",
    "v1.0": "v1.0-20240301",
    "v1": "v1.0-20240301",
}
RIG_TYPES = frozenset(
    {"biped", "quadruped", "hexapod", "octopod", "avian", "serpentine", "aquatic", "others"}
)
RIG_SPECS = frozenset({"mixamo", "tripo", "actorcore", "unity", "unreal", "vrm"})
ANIM_OUT_FORMATS = frozenset({"glb", "fbx"})


def require_non_empty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ToolInputError(f"{field} must be a non-empty string")
    return value.strip()


def optional_bool(value: Any, field: str) -> bool | None:
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ToolInputError(f"{field} must be a boolean")
    return value


def optional_int(
    value: Any,
    field: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolInputError(f"{field} must be an integer")
    if min_value is not None and value < min_value:
        raise ToolInputError(f"{field} must be >= {min_value} (got {value})")
    if max_value is not None and value > max_value:
        raise ToolInputError(f"{field} must be <= {max_value} (got {value})")
    return value


def optional_float(
    value: Any,
    field: str,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolInputError(f"{field} must be a finite number")
    num = float(value)
    if not math.isfinite(num):
        raise ToolInputError(f"{field} must be finite")
    if min_value is not None and num < min_value:
        raise ToolInputError(f"{field} must be >= {min_value} (got {num})")
    if max_value is not None and num > max_value:
        raise ToolInputError(f"{field} must be <= {max_value} (got {num})")
    return num


def optional_str_list(
    value: Any,
    field: str,
    *,
    min_len: int = 1,
    max_len: int | None = None,
) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        raise ToolInputError(f"{field} must be a list of non-empty strings")
    if len(value) < min_len:
        raise ToolInputError(f"{field} must contain at least {min_len} item(s)")
    if max_len is not None and len(value) > max_len:
        raise ToolInputError(f"{field} supports at most {max_len} item(s) (got {len(value)})")
    cleaned: list[str] = []
    for idx, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise ToolInputError(f"{field}[{idx}] must be a non-empty string")
        cleaned.append(item.strip())
    return cleaned


def validate_local_upload_file(file_path: str, *, kind: str) -> tuple[Path, str, int]:
    """Validate a local image or 3D model file prior to upload.

    Returns (resolved_path, extension_lower, size_bytes).
    """
    raw = require_non_empty_str(file_path, "file_path")
    path = Path(raw).expanduser()
    if not path.exists():
        raise ToolInputError(f"Local file does not exist: {path}")
    if not path.is_file():
        raise ToolInputError(f"Path is not a regular file: {path}")
    ext = path.suffix.lower()
    size = path.stat().st_size
    if size <= 0:
        raise ToolInputError(f"Local file is empty: {path}")

    if kind == "image":
        if ext not in ALLOWED_IMAGE_EXTENSIONS:
            raise ToolInputError(
                f"Unsupported image extension {ext!r}; allowed: {', '.join(sorted(ALLOWED_IMAGE_EXTENSIONS))}"
            )
        if size > MAX_IMAGE_UPLOAD_BYTES:
            raise ToolInputError(
                f"Image file exceeds 20 MB limit ({size} bytes > {MAX_IMAGE_UPLOAD_BYTES} bytes)"
            )
    elif kind == "model":
        if ext not in ALLOWED_MODEL_EXTENSIONS:
            raise ToolInputError(
                f"Unsupported 3D model extension {ext!r}; allowed: {', '.join(sorted(ALLOWED_MODEL_EXTENSIONS))}"
            )
        if size > MAX_PRESIGN_MODEL_UPLOAD_BYTES:
            raise ToolInputError(
                f"3D model file exceeds 150 MB limit ({size} bytes > {MAX_PRESIGN_MODEL_UPLOAD_BYTES} bytes)"
            )
    else:
        raise ToolInputError(f"Unknown upload kind: {kind!r}")

    return path.resolve(), ext, size


def validate_input_ref(
    value: Any,
    *,
    field: str = "input",
    kind: str = "image",
    allow_file_token: bool = True,
    allow_url: bool = True,
    allow_task_id: bool = True,
    allow_file_path: bool = True,
) -> dict[str, Any]:
    """Validate a Tripo V3 input reference ({file_token | url | task_id | file_path})."""
    if not isinstance(value, dict) or not value:
        raise ToolInputError(f"{field} must be a non-empty object")

    allowed_keys: set[str] = set()
    if allow_file_token:
        allowed_keys.add("file_token")
    if allow_url:
        allowed_keys.add("url")
    if allow_task_id:
        allowed_keys.add("task_id")
    if allow_file_path:
        allowed_keys.add("file_path")

    unknown = set(value.keys()) - allowed_keys
    if unknown:
        disallowed = ", ".join(sorted(unknown))
        allowed_str = ", ".join(sorted(allowed_keys))
        raise ToolInputError(f"{field} contains disallowed key(s): {disallowed} (allowed: {allowed_str})")

    present = [k for k in ("file_token", "url", "task_id", "file_path") if k in value and value[k] is not None]
    if len(present) != 1:
        allowed_str = ", ".join(sorted(allowed_keys))
        raise ToolInputError(f"{field} must specify exactly one of: {allowed_str}")

    key = present[0]
    raw_val = require_non_empty_str(value[key], f"{field}.{key}")
    if key == "url":
        return {"url": validate_https_url(raw_val)}
    if key == "file_path":
        resolved, _, _ = validate_local_upload_file(raw_val, kind=kind)
        return {"file_path": str(resolved)}
    return {key: raw_val}


def normalize_3d_model_version(raw: Any) -> str:
    if raw is None:
        return DEFAULT_3D_MODEL
    if not isinstance(raw, str) or not raw.strip():
        raise ToolInputError("model_version must be a non-empty string")
    if raw.strip().lower() in {"v2.5", "tripo-v2.5", "v2.5-20250123"}:
        raise ToolInputError("3D model v2.5-20250123 retired on 2026-12-01 (API code 2015); use v3.1-20260211, v3.0-20250812, P1-20260311 or P2-20260801")
    canonical = MODEL_3D_ALIASES.get(raw.strip().lower())
    if canonical is None:
        raise ToolInputError(
            f"Unsupported 3D model_version {raw!r}. Supported wire models: "
            "P2-20260801, v3.1-20260211, P1-20260311, v3.0-20250812."
        )
    return canonical


def normalize_texture_model_version(raw: Any, *, field: str = "model_version") -> str:
    if raw is None:
        return DEFAULT_TEXTURE_MODEL
    value = require_non_empty_str(raw, field).lower()
    if value in {"v2.5", "v2.5-20250123"}:
        raise ToolInputError("Texture model v2.5-20250123 retired on 2026-12-01 (API code 2015); use v3.5-20260815 or v3.0-20250812")
    canonical = TEXTURE_MODEL_ALIASES.get(value)
    if canonical is None:
        raise ToolInputError(f"Unsupported {field} {raw!r}; allowed texture versions: v3.5-20260815, v3.0-20250812")
    return canonical


def normalize_2d_model(raw: Any, *, mode: str) -> str:
    if raw is None:
        return DEFAULT_TEXT_TO_IMAGE_MODEL if mode == "text_to_image" else DEFAULT_IMAGE_TO_IMAGE_MODEL
    if not isinstance(raw, str) or not raw.strip():
        raise ToolInputError("model must be a non-empty string")
    canonical = IMAGE_2D_ALIASES.get(raw.strip().lower())
    if canonical is None:
        raise ToolInputError(
            f"Unsupported 2D model {raw!r}. Supported: {', '.join(sorted(IMAGE_2D_MODELS))} "
            "(aliases: gemini-2.5-flash, gemini-3-pro, gemini-3.1-flash)."
        )
    if mode == "image_to_image" and canonical == "seedream_v4":
        raise ToolInputError("image-to-image does not accept model 'seedream_v4'; use 'seedream_v5' or another supported model")
    return canonical


def max_inputs_for_2d_model(model: str) -> int:
    if model.startswith("seedream"):
        return 4
    if model.startswith("banana"):
        return 10
    if model.startswith("chat_image"):
        return 16
    return 4


def _validate_common_3d_options(args: dict[str, Any], *, is_multiview: bool = False) -> dict[str, Any]:
    model_version = normalize_3d_model_version(args.get("model_version"))
    payload: dict[str, Any] = {"model_version": model_version}

    texture = optional_bool(args.get("texture"), "texture")
    pbr = optional_bool(args.get("pbr"), "pbr")
    quad = optional_bool(args.get("quad"), "quad")
    smart_low_poly = optional_bool(args.get("smart_low_poly"), "smart_low_poly")
    generate_parts = optional_bool(args.get("generate_parts"), "generate_parts")
    auto_size = optional_bool(args.get("auto_size"), "auto_size")
    export_uv = optional_bool(args.get("export_uv"), "export_uv")
    delight = optional_bool(args.get("delight"), "delight")
    compress = args.get("compress")

    texture_quality = args.get("texture_quality")
    if texture_quality is not None:
        tq = require_non_empty_str(texture_quality, "texture_quality").lower()
        if tq not in TEXTURE_QUALITIES:
            raise ToolInputError(
                f"Invalid texture_quality {texture_quality!r}; allowed: {', '.join(sorted(TEXTURE_QUALITIES))}"
            )
        texture_quality = tq

    geometry_quality = args.get("geometry_quality")
    if geometry_quality is not None:
        gq = require_non_empty_str(geometry_quality, "geometry_quality").lower()
        if gq not in GEOMETRY_QUALITIES:
            raise ToolInputError(
                f"Invalid geometry_quality {geometry_quality!r}; allowed: {', '.join(sorted(GEOMETRY_QUALITIES))}"
            )
        geometry_quality = gq

    texture_alignment = args.get("texture_alignment")
    if texture_alignment is not None:
        ta = require_non_empty_str(texture_alignment, "texture_alignment").lower()
        if ta not in TEXTURE_ALIGNMENTS:
            raise ToolInputError(
                f"Invalid texture_alignment {texture_alignment!r}; allowed: {', '.join(sorted(TEXTURE_ALIGNMENTS))}"
            )
        texture_alignment = ta

    orientation = args.get("orientation")
    if orientation is not None:
        ori = require_non_empty_str(orientation, "orientation").lower()
        if ori not in ORIENTATIONS:
            raise ToolInputError(
                f"Invalid orientation {orientation!r}; allowed: {', '.join(sorted(ORIENTATIONS))}"
            )
        orientation = ori

    face_limit = optional_int(args.get("face_limit"), "face_limit", min_value=1)
    model_seed = optional_int(args.get("model_seed"), "model_seed", min_value=0)
    texture_seed = optional_int(args.get("texture_seed"), "texture_seed", min_value=0)
    image_seed = optional_int(args.get("image_seed"), "image_seed", min_value=0)

    # Model-specific constraints
    if model_version == "P1-20260311":
        if quad:
            raise ToolInputError("Model P1-20260311 does not support quad=true")
        if smart_low_poly:
            raise ToolInputError("Model P1-20260311 does not support smart_low_poly=true")
        if generate_parts:
            raise ToolInputError("Model P1-20260311 does not support generate_parts=true")
        if geometry_quality is not None:
            raise ToolInputError("Model P1-20260311 does not support geometry_quality")
        if face_limit is not None and not (50 <= face_limit <= 20000):
            raise ToolInputError(f"Model P1-20260311 requires face_limit between 50 and 20000 (got {face_limit})")
    elif model_version == "P2-20260801":
        if smart_low_poly:
            raise ToolInputError("Model P2-20260801 does not support smart_low_poly=true")
        if generate_parts:
            raise ToolInputError("Model P2-20260801 does not support generate_parts=true")
        if geometry_quality is not None:
            raise ToolInputError("Model P2-20260801 does not support geometry_quality")
        if face_limit is not None:
            max_faces = 25000 if quad else 50000
            if not (48 <= face_limit <= max_faces):
                mode_label = "quad" if quad else "triangle"
                raise ToolInputError(
                    f"Model P2-20260801 ({mode_label}) requires face_limit between 48 and {max_faces} (got {face_limit})"
                )
    elif model_version in {"v3.1-20260211", "v3.0-20250812"}:
        if smart_low_poly and generate_parts:
            raise ToolInputError(f"Model {model_version} does not allow smart_low_poly=true together with generate_parts=true")
        if smart_low_poly and face_limit is not None:
            max_faces = 10000 if quad else 20000
            if not (500 <= face_limit <= max_faces):
                mode_label = "quad" if quad else "triangle"
                raise ToolInputError(
                    f"Model {model_version} with smart_low_poly=true ({mode_label}) requires face_limit "
                    f"between 500 and {max_faces} (got {face_limit})"
                )
        if not smart_low_poly and face_limit is not None:
            max_faces = 150000 if quad else (2000000 if geometry_quality == "detailed" else
                                           1500000 if model_version == "v3.1-20260211" else 1000000)
            if face_limit > max_faces:
                raise ToolInputError(f"Model {model_version} requires face_limit <= {max_faces} for this topology and geometry quality")
        if generate_parts and (texture is not False or pbr is not False or quad):
            raise ToolInputError("generate_parts=true requires texture=false and pbr=false, with quad=false and smart_low_poly=false")

    # PBR forces texture on at the API; mirror that in the plan and estimate.
    if pbr is True:
        texture = True
    elif texture is False and pbr is None:
        pbr = False

    # Populate optional fields cleanly
    if texture is not None:
        payload["texture"] = texture
    if pbr is not None:
        payload["pbr"] = pbr
    if texture_quality is not None:
        payload["texture_quality"] = texture_quality
    if args.get("texture_version") is not None:
        payload["texture_version"] = normalize_texture_model_version(args["texture_version"], field="texture_version")
    if delight is not None:
        payload["delight"] = delight
    if texture_alignment is not None:
        payload["texture_alignment"] = texture_alignment
    if geometry_quality is not None:
        payload["geometry_quality"] = geometry_quality
    if face_limit is not None:
        payload["face_limit"] = face_limit
    if quad is not None:
        payload["quad"] = quad
    if smart_low_poly is not None:
        payload["smart_low_poly"] = smart_low_poly
    if generate_parts is not None:
        payload["generate_parts"] = generate_parts
    if auto_size is not None:
        payload["auto_size"] = auto_size
    if export_uv is not None:
        payload["export_uv"] = export_uv
    if args.get("export_orientation") is not None:
        export_orientation = require_non_empty_str(args["export_orientation"], "export_orientation").lower()
        if export_orientation not in EXPORT_ORIENTATIONS:
            raise ToolInputError("export_orientation must be one of +x, -x, +y, -y")
        payload["export_orientation"] = export_orientation
    if orientation is not None and not is_multiview:
        payload["orientation"] = orientation
    elif orientation is not None:
        payload["orientation"] = orientation
    if model_seed is not None:
        payload["model_seed"] = model_seed
    if texture_seed is not None:
        payload["texture_seed"] = texture_seed
    if image_seed is not None:
        payload["image_seed"] = image_seed
    if compress is not None:
        comp = require_non_empty_str(compress, "compress")
        if comp != "geometry":
            raise ToolInputError(f"Unsupported compress value {compress!r}; expected 'geometry'")
        payload["compress"] = comp

    return payload


def build_text_to_model_payload(args: dict[str, Any]) -> dict[str, Any]:
    prompt = require_non_empty_str(args.get("prompt"), "prompt")
    payload = _validate_common_3d_options(args)
    payload["prompt"] = prompt
    negative = args.get("negative_prompt")
    if negative is not None:
        payload["negative_prompt"] = require_non_empty_str(negative, "negative_prompt")
    return payload


def build_image_to_model_payload(args: dict[str, Any]) -> dict[str, Any]:
    ref = validate_input_ref(
        args.get("input"),
        field="input",
        kind="image",
        allow_file_token=True,
        allow_url=True,
        allow_task_id=True,
        allow_file_path=True,
    )
    payload = _validate_common_3d_options(args)
    payload["input"] = ref
    autofix = optional_bool(args.get("enable_image_autofix"), "enable_image_autofix")
    if autofix is not None:
        payload["enable_image_autofix"] = autofix
    return payload


def build_multiview_to_model_payload(args: dict[str, Any]) -> dict[str, Any]:
    raw_inputs = args.get("inputs")
    if raw_inputs is not None:
        if not isinstance(raw_inputs, list) or not raw_inputs:
            raise ToolInputError("inputs must be a non-empty list")
        if len(raw_inputs) == 1 and isinstance(raw_inputs[0], dict) and "task_id" in raw_inputs[0]:
            single = validate_input_ref(
                raw_inputs[0],
                field="inputs[0]",
                kind="image",
                allow_file_token=False,
                allow_url=False,
                allow_task_id=True,
                allow_file_path=False,
            )
            validated_inputs: list[dict[str, Any]] = [single]
        else:
            validated_inputs = _validate_view_images(raw_inputs, "inputs")
    else:
        # Convenience named view arguments: multiview_task_id OR front + left/back/right
        mv_task = args.get("multiview_task_id")
        if mv_task is not None:
            validated_inputs = [{"task_id": require_non_empty_str(mv_task, "multiview_task_id")}]
        else:
            front = args.get("front")
            if front is None:
                raise ToolInputError(
                    "Provide either inputs, multiview_task_id, or named views with front and at least one other view"
                )
            slots: list[dict[str, Any]] = []
            non_empty = 0
            for view_name in MULTIVIEW_VIEWS:
                raw_view = args.get(view_name)
                if raw_view is None:
                    slots.append({})
                else:
                    slots.append(
                        validate_input_ref(
                            raw_view,
                            field=view_name,
                            kind="image",
                            allow_file_token=True,
                            allow_url=True,
                            allow_task_id=False,
                            allow_file_path=True,
                        )
                    )
                    non_empty += 1
            if not slots[0]:
                raise ToolInputError("front view is required for multiview-to-model")
            if non_empty < 2:
                raise ToolInputError("multiview-to-model requires at least 2 views (front + at least one of left/back/right)")
            # Trim trailing empty slots while keeping positional indices intact
            while len(slots) > 2 and not slots[-1]:
                slots.pop()
            validated_inputs = slots

    payload = _validate_common_3d_options(args, is_multiview=True)
    payload["inputs"] = validated_inputs
    return payload


def build_image_to_splat_payload(args: dict[str, Any]) -> dict[str, Any]:
    ref = validate_input_ref(
        args.get("input"),
        field="input",
        kind="image",
        allow_file_token=True,
        allow_url=True,
        allow_task_id=True,
        allow_file_path=True,
    )
    payload: dict[str, Any] = {"input": ref}
    model_seed = optional_int(args.get("model_seed"), "model_seed", min_value=0)
    if model_seed is not None:
        payload["model_seed"] = model_seed
    return payload


def _normalize_image_size(raw: Any, model: str, field: str) -> str:
    size = require_non_empty_str(raw, field).lower().replace("k", "K")
    if size == "auto" and model.startswith("chat_image_2"):
        return size
    tiers = {
        "seedream_v4": {"2K", "4K"}, "seedream_v5": {"2K", "3K"},
        "banana_pro": {"1K", "2K", "4K"}, "banana2": {"0.5K", "1K", "2K", "4K"},
    }
    if size in tiers.get(model, set()):
        return size
    match = re.fullmatch(r"([1-9][0-9]{0,5})x([1-9][0-9]{0,5})", size)
    if match is None:
        raise ToolInputError(f"Unsupported {field} {size!r} for {model}; use a documented model size or WIDTHxHEIGHT pixels")
    width, height = map(int, match.groups())
    if model == "banana2":
        raise ToolInputError("banana2 requires a semantic size: 0.5K, 1K, 2K or 4K")
    if model == "banana":
        fixed = {"1024x1024", "832x1248", "1248x832", "864x1184", "1184x864", "896x1152",
                 "1152x896", "768x1344", "1344x768", "1536x672", "2048x2048"}
        if size not in fixed:
            raise ToolInputError("banana only supports its documented fixed pixel sizes")
    elif model.startswith("chat_image_2"):
        if max(width, height) > 3840 or width % 16 or height % 16 or max(width, height) > 3 * min(width, height) or not 655360 <= width * height <= 8294400:
            raise ToolInputError("Chat image size requires edges <=3840px and multiples of 16, aspect ratio <=3:1, and 655360–8294400 total pixels")
    elif model.startswith("seedream"):
        # Published bounds are rounded to 3.69–10.40 / 16.78 MP.
        maximum = 10400000 if model == "seedream_v5" else 16780000
        if not 3686400 <= width * height <= maximum or max(width, height) > 16 * min(width, height):
            raise ToolInputError(f"{model} size requires ~3.69–{maximum / 1000000:.2f} MP and aspect ratio between 1:16 and 16:1")
    return size


def build_generate_image_payload(args: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    """Validate 2D image generation arguments.

    Returns (endpoint, mode, payload) where mode is 'text_to_image' or 'image_to_image'.
    """
    raw_mode = args.get("mode")
    has_single = args.get("input") is not None
    has_multi = args.get("inputs") is not None
    if has_single and has_multi:
        raise ToolInputError("Specify either 'input' or 'inputs', not both")

    if raw_mode is not None:
        mode = require_non_empty_str(raw_mode, "mode").lower()
        if mode not in {"auto", "text_to_image", "image_to_image"}:
            raise ToolInputError("mode must be one of: auto, text_to_image, image_to_image")
    else:
        mode = "auto"

    if mode == "auto":
        mode = "image_to_image" if (has_single or has_multi) else "text_to_image"

    if mode == "text_to_image" and (has_single or has_multi):
        raise ToolInputError("text_to_image mode does not accept input/inputs; use image_to_image or mode='auto'")
    if mode == "image_to_image" and not (has_single or has_multi):
        raise ToolInputError("image_to_image mode requires 'input' or 'inputs'")

    model = normalize_2d_model(args.get("model"), mode=mode)
    template = args.get("template")
    if template is not None:
        template = require_non_empty_str(template, "template").lower()
        if template not in IMAGE_EDIT_TEMPLATES:
            raise ToolInputError(f"Invalid template {template!r}; allowed: {', '.join(sorted(IMAGE_EDIT_TEMPLATES))}")
    t_pose = optional_bool(args.get("t_pose"), "t_pose")
    if t_pose is True:
        if template is not None and template != "t_pose":
            raise ToolInputError("t_pose=true conflicts with template; use template=t_pose or omit t_pose")
        template = "t_pose"
    if template is not None and mode != "image_to_image":
        raise ToolInputError("template and t_pose=true require image_to_image input/inputs")

    payload: dict[str, Any] = {"model": model}
    if args.get("prompt") is not None or template is None:
        payload["prompt"] = require_non_empty_str(args.get("prompt"), "prompt")
    if template is not None:
        payload["template"] = template

    negative = args.get("negative_prompt")
    if negative is not None:
        payload["negative_prompt"] = require_non_empty_str(negative, "negative_prompt")

    output_format = args.get("output_format")
    if output_format is not None:
        fmt = require_non_empty_str(output_format, "output_format").lower()
        if fmt not in IMAGE_OUTPUT_FORMATS:
            raise ToolInputError(
                f"Invalid output_format {output_format!r}; allowed: {', '.join(sorted(IMAGE_OUTPUT_FORMATS))}"
            )
        payload["output_format"] = fmt

    background = args.get("background")
    if background is not None:
        bg = require_non_empty_str(background, "background").lower()
        if bg not in IMAGE_BACKGROUNDS:
            raise ToolInputError(
                f"Invalid background {background!r}; allowed: {', '.join(sorted(IMAGE_BACKGROUNDS))}"
            )
        if bg == "transparent" and payload.get("output_format") != "png":
            raise ToolInputError("background='transparent' requires output_format='png'")
        payload["background"] = bg

    if args.get("aspect_ratio") is not None:
        payload["aspect_ratio"] = require_non_empty_str(args["aspect_ratio"], "aspect_ratio")

    # The V3 API reads size only. Keep the legacy MCP resolution spelling as
    # an alias so pricing and the submitted HTTP body use the same value.
    sizes: dict[str, str] = {}
    for name in ("size", "resolution"):
        if args.get(name) is not None:
            sizes[name] = _normalize_image_size(args[name], model, name)
    if len(set(sizes.values())) > 1:
        raise ToolInputError("size and resolution conflict; supply one output size or matching values")
    if sizes:
        payload["size"] = next(iter(sizes.values()))

    if args.get("quality") is not None:
        quality = require_non_empty_str(args["quality"], "quality").lower()
        if model == "chat_image_2":
            allowed_qualities = {"low", "medium", "high"}
        elif model in {"chat_image_2.5_flare", "chat_image_2.5_sunburst"}:
            allowed_qualities = {"low", "medium", "high", "xhigh", "max"}
        else:
            raise ToolInputError("quality is only supported by chat_image_2 and chat_image_2.5 models; omit it for this model")
        if quality not in allowed_qualities:
            raise ToolInputError(f"Invalid quality {quality!r} for {model}; allowed: {', '.join(sorted(allowed_qualities))}. quality=auto is not supported")
        payload["quality"] = quality

    seed = optional_int(args.get("seed"), "seed", min_value=0)
    if seed is not None:
        payload["seed"] = seed

    if mode == "image_to_image":
        max_refs = max_inputs_for_2d_model(model)
        if has_single:
            payload["input"] = validate_input_ref(
                args["input"],
                field="input",
                kind="image",
                allow_file_token=True,
                allow_url=True,
                allow_task_id=True,
                allow_file_path=True,
            )
        else:
            raw_list = args["inputs"]
            if not isinstance(raw_list, list) or not raw_list:
                raise ToolInputError("inputs must be a non-empty list")
            if len(raw_list) > max_refs:
                raise ToolInputError(
                    f"Model {model!r} supports at most {max_refs} input image(s) (got {len(raw_list)})"
                )
            payload["inputs"] = [
                validate_input_ref(
                    item,
                    field=f"inputs[{idx}]",
                    kind="image",
                    allow_file_token=True,
                    allow_url=True,
                    allow_task_id=True,
                    allow_file_path=True,
                )
                for idx, item in enumerate(raw_list)
            ]

    endpoint = "/v3/generation/text-to-image" if mode == "text_to_image" else "/v3/generation/image-to-image"
    return endpoint, mode, payload


def build_image_to_multiview_payload(args: dict[str, Any]) -> dict[str, Any]:
    ref = validate_input_ref(
        args.get("input"),
        field="input",
        kind="image",
        allow_file_token=True,
        allow_url=True,
        allow_task_id=True,
        allow_file_path=True,
    )
    return {"input": ref}


def build_edit_multiview_payload(args: dict[str, Any]) -> dict[str, Any]:
    ref = validate_input_ref(
        args.get("input"),
        field="input",
        kind="image",
        allow_file_token=True,
        allow_url=True,
        allow_task_id=True,
        allow_file_path=True,
    )
    raw_prompts = args.get("prompts")
    if not isinstance(raw_prompts, list) or not (1 <= len(raw_prompts) <= 4):
        raise ToolInputError("prompts must be a list of 1 to 4 {view, prompt} objects")
    seen_views: set[str] = set()
    cleaned_prompts: list[dict[str, str]] = []
    for idx, item in enumerate(raw_prompts):
        if not isinstance(item, dict):
            raise ToolInputError(f"prompts[{idx}] must be an object with 'view' and 'prompt'")
        view = require_non_empty_str(item.get("view"), f"prompts[{idx}].view").lower()
        if view not in MULTIVIEW_VIEW_SET:
            raise ToolInputError(
                f"prompts[{idx}].view must be one of: {', '.join(MULTIVIEW_VIEWS)} (got {view!r})"
            )
        if view in seen_views:
            raise ToolInputError(f"Duplicate view {view!r} in prompts")
        seen_views.add(view)
        prompt = require_non_empty_str(item.get("prompt"), f"prompts[{idx}].prompt")
        cleaned_prompts.append({"view": view, "prompt": prompt})

    return {"input": ref, "prompts": cleaned_prompts}


def _validate_texture_image(value: Any, field: str, *, allow_object: bool = False) -> dict[str, Any]:
    """Normalize the documented token/URL, typed reference and storage object forms."""
    if isinstance(value, str):
        clean = require_non_empty_str(value, field)
        value = {"url" if "://" in clean else "file_token": clean}
    if allow_object and isinstance(value, dict) and set(value) == {"object"}:
        obj = value["object"]
        if not isinstance(obj, dict) or set(obj) != {"bucket", "key"}:
            raise ToolInputError(f"{field}.object must contain exactly bucket and key")
        return {"object": {key: require_non_empty_str(obj[key], f"{field}.object.{key}") for key in ("bucket", "key")}}
    return validate_input_ref(value, field=field, kind="image", allow_task_id=False)


def _validate_view_images(raw: Any, field: str, *, exact_slots: bool = False) -> list[Any]:
    if not isinstance(raw, list) or not 2 <= len(raw) <= 4:
        raise ToolInputError(f"{field} requires 2 to 4 views with front and at least one other view")
    keyed = any(isinstance(item, dict) and bool(set(item) & MULTIVIEW_VIEW_SET) for item in raw)
    if keyed:
        result: list[Any] = []
        seen: set[str] = set()
        for index, item in enumerate(raw):
            if not isinstance(item, dict) or len(item) != 1 or not set(item) <= MULTIVIEW_VIEW_SET:
                raise ToolInputError(f"{field} must not mix view-key objects and positional references")
            view, value = next(iter(item.items()))
            if view in seen:
                raise ToolInputError(f"{field} contains duplicate {view} view")
            seen.add(view)
            result.append({view: _validate_texture_image(value, f"{field}[{index}].{view}", allow_object=True)})
        if "front" not in seen:
            raise ToolInputError(f"{field} requires a front view")
        return result
    if exact_slots and len(raw) != 4:
        raise ToolInputError(f"{field} positional format requires 4 slots [front, left, back, right]; use null for missing views")
    result = []
    for index, value in enumerate(raw):
        if value is None or value == "" or value == {}:
            result.append({})
        else:
            result.append(_validate_texture_image(value, f"{field}[{index}]"))
    if not result[0] or sum(bool(item) for item in result) < 2:
        raise ToolInputError(f"{field} requires front and at least one other non-empty view")
    return result


def build_texture_payload(args: dict[str, Any]) -> dict[str, Any]:
    if "texture" in args:
        raise ToolInputError("The V3 texture endpoint does not accept texture; omit it and configure pbr, texture_quality and texture_prompt")
    ref = validate_input_ref(
        args.get("input"),
        field="input",
        kind="model",
        allow_file_token=True,
        allow_url=True,
        allow_task_id=True,
        allow_file_path=True,
    )
    raw_mv = args.get("model_version")
    model_version = normalize_texture_model_version(raw_mv)

    payload: dict[str, Any] = {
        "input": ref,
        "model_version": model_version,
    }

    texture_quality = args.get("texture_quality")
    if texture_quality is not None:
        tq = require_non_empty_str(texture_quality, "texture_quality").lower()
        if tq not in TEXTURE_QUALITIES:
            raise ToolInputError(f"Invalid texture_quality {texture_quality!r}")
        payload["texture_quality"] = tq

    for bool_key in ("pbr", "bake", "delight"):
        val = optional_bool(args.get(bool_key), bool_key)
        if val is not None:
            payload[bool_key] = val
    # Pinning the effective model must not accidentally change the implicit
    # API default: omitted model uses v3.5 with delight=false.
    if raw_mv is None and "delight" not in payload:
        payload["delight"] = False
    if args.get("compress") is not None:
        compress = require_non_empty_str(args["compress"], "compress")
        if compress != "geometry":
            raise ToolInputError("compress must be 'geometry'")
        payload["compress"] = compress

    ta = args.get("texture_alignment")
    if ta is not None:
        ta_clean = require_non_empty_str(ta, "texture_alignment").lower()
        if ta_clean not in TEXTURE_ALIGNMENTS:
            raise ToolInputError(f"Invalid texture_alignment {ta!r}")
        payload["texture_alignment"] = ta_clean

    seed = optional_int(args.get("texture_seed"), "texture_seed", min_value=0)
    if seed is not None:
        payload["texture_seed"] = seed

    part_names = optional_str_list(args.get("part_names"), "part_names")
    if part_names is not None:
        payload["part_names"] = part_names

    raw_prompt = args.get("texture_prompt")
    if raw_prompt is not None:
        if not isinstance(raw_prompt, dict) or not raw_prompt:
            raise ToolInputError("texture_prompt must be a non-empty object")
        cleaned_tp: dict[str, Any] = {}
        unknown = set(raw_prompt) - {"text", "style_image", "image", "images"}
        if unknown:
            raise ToolInputError(f"texture_prompt contains unsupported fields: {', '.join(sorted(unknown))}")
        modes = [key for key in ("text", "image", "images") if raw_prompt.get(key) is not None]
        if len(modes) != 1:
            raise ToolInputError("texture_prompt requires exactly one of text, image or images")
        if raw_prompt.get("style_image") is not None and modes != ["text"]:
            raise ToolInputError("texture_prompt.style_image is only supported alongside text")
        if raw_prompt.get("text") is not None:
            cleaned_tp["text"] = require_non_empty_str(raw_prompt["text"], "texture_prompt.text")
        if raw_prompt.get("style_image") is not None:
            cleaned_tp["style_image"] = _validate_texture_image(raw_prompt["style_image"], "texture_prompt.style_image")
        if raw_prompt.get("image") is not None:
            cleaned_tp["image"] = _validate_texture_image(raw_prompt["image"], "texture_prompt.image")
        if raw_prompt.get("images") is not None:
            cleaned_tp["images"] = _validate_view_images(raw_prompt["images"], "texture_prompt.images", exact_slots=True)
        if not cleaned_tp:
            raise ToolInputError("texture_prompt must specify text, image, images, or style_image")
        payload["texture_prompt"] = cleaned_tp

    return payload


def build_convert_payload(args: dict[str, Any]) -> dict[str, Any]:
    ref = validate_input_ref(
        args.get("input"),
        field="input",
        kind="model",
        allow_file_token=True,
        allow_url=True,
        allow_task_id=True,
        allow_file_path=True,
    )
    fmt = require_non_empty_str(args.get("format"), "format").upper()
    if fmt not in CONVERT_FORMATS:
        raise ToolInputError(f"Unsupported convert format {fmt!r}; allowed: {', '.join(sorted(CONVERT_FORMATS))}")

    payload: dict[str, Any] = {"input": ref, "format": fmt}

    fbx_preset = args.get("fbx_preset")
    if fbx_preset is not None:
        preset = require_non_empty_str(fbx_preset, "fbx_preset").lower()
        if preset not in FBX_PRESETS:
            raise ToolInputError(f"Invalid fbx_preset {fbx_preset!r}; allowed: {', '.join(sorted(FBX_PRESETS))}")
        payload["fbx_preset"] = preset

    for bool_key in (
        "quad",
        "force_symmetry",
        "flatten_bottom",
        "pivot_to_center_bottom",
        "with_animation",
        "animate_in_place",
        "pack_uv",
        "bake",
        "export_vertex_colors",
    ):
        val = optional_bool(args.get(bool_key), bool_key)
        if val is not None:
            payload[bool_key] = val

    face_limit = optional_int(args.get("face_limit"), "face_limit", min_value=1)
    if face_limit is not None:
        payload["face_limit"] = face_limit

    texture_size = optional_int(args.get("texture_size"), "texture_size", min_value=128, max_value=8192)
    if texture_size is not None:
        payload["texture_size"] = texture_size

    flatten_threshold = optional_float(args.get("flatten_bottom_threshold"), "flatten_bottom_threshold", min_value=0.0)
    if flatten_threshold is not None:
        payload["flatten_bottom_threshold"] = flatten_threshold

    scale_factor = optional_float(args.get("scale_factor"), "scale_factor", min_value=0.0001)
    if scale_factor is not None:
        payload["scale_factor"] = scale_factor

    if args.get("texture_format") is not None:
        texture_format = require_non_empty_str(args["texture_format"], "texture_format").upper()
        if texture_format not in {"JPEG", "PNG", "WEBP", "BMP", "DPX", "HDR", "OPEN_EXR", "TARGA", "TIFF"}:
            raise ToolInputError("Unsupported texture_format")
        payload["texture_format"] = texture_format
    if args.get("export_orientation") is not None:
        axis = require_non_empty_str(args["export_orientation"], "export_orientation").lower()
        if axis not in EXPORT_ORIENTATIONS:
            raise ToolInputError("export_orientation must be one of +x, -x, +y, -y")
        payload["export_orientation"] = axis
    if args.get("texture_packaging") is not None:
        packaging = require_non_empty_str(args["texture_packaging"], "texture_packaging").lower()
        if packaging not in {"embedded", "zip"} or fmt != "FBX":
            raise ToolInputError("texture_packaging must be embedded or zip and requires format=FBX")
        payload["texture_packaging"] = packaging
    if payload.get("force_symmetry") is True and payload.get("quad") is not True:
        raise ToolInputError("force_symmetry=true requires quad=true")
    if payload.get("export_vertex_colors") is True and fmt not in {"OBJ", "GLTF"}:
        raise ToolInputError("export_vertex_colors=true is only valid for OBJ or GLTF")

    part_names = optional_str_list(args.get("part_names"), "part_names")
    if part_names is not None:
        payload["part_names"] = part_names

    return payload


def build_decimate_payload(args: dict[str, Any]) -> dict[str, Any]:
    ref = validate_input_ref(
        args.get("input"),
        field="input",
        kind="model",
        allow_file_token=True,
        allow_url=True,
        allow_task_id=True,
        allow_file_path=True,
    )
    raw_mv = args.get("model_version")
    if raw_mv is None:
        model_version = DEFAULT_DECIMATE_MODEL
    else:
        mv_str = require_non_empty_str(raw_mv, "model_version").lower()
        model_version = DECIMATE_MODEL_ALIASES.get(mv_str)
        if model_version is None:
            raise ToolInputError(f"Unsupported decimate model_version {raw_mv!r}; allowed: v3.0, v2.0, v1.0")

    face_limit = optional_int(args.get("face_limit"), "face_limit", min_value=1)
    quad = optional_bool(args.get("quad"), "quad")
    bake = optional_bool(args.get("bake"), "bake")
    smart_uv = optional_bool(args.get("smart_uv"), "smart_uv")
    part_names = optional_str_list(args.get("part_names"), "part_names")

    if model_version == "v1.0":
        if face_limit is None:
            raise ToolInputError("decimate model_version 'v1.0' requires face_limit")
        if bake is not None:
            raise ToolInputError("decimate model_version 'v1.0' does not accept bake")
        if part_names is not None:
            raise ToolInputError("decimate model_version 'v1.0' does not accept part_names")

    if smart_uv is not None and model_version != "v3.0":
        raise ToolInputError(f"smart_uv is only supported on decimate model_version 'v3.0' (got {model_version!r}); omit it on older models")
    if face_limit is not None:
        min_faces = 1 if model_version == "v1.0" else 500
        max_faces = (150000 if quad else 2000000) if model_version == "v1.0" else (10000 if quad else 20000)
        if not min_faces <= face_limit <= max_faces:
            raise ToolInputError(f"Retopology {model_version} requires face_limit between {min_faces} and {max_faces} for this topology")

    payload: dict[str, Any] = {
        "input": ref,
        "model_version": model_version,
    }
    if face_limit is not None:
        payload["face_limit"] = face_limit
    if quad is not None:
        payload["quad"] = quad
    if bake is not None:
        payload["bake"] = bake
    if smart_uv is not None:
        payload["smart_uv"] = smart_uv
    if part_names is not None:
        payload["part_names"] = part_names

    return payload


def build_smart_uv_payload(args: dict[str, Any]) -> dict[str, Any]:
    ref = validate_input_ref(
        args.get("input"),
        field="input",
        kind="model",
        allow_file_token=True,
        allow_url=True,
        allow_task_id=True,
        allow_file_path=True,
    )
    payload: dict[str, Any] = {"input": ref}
    if args.get("model_version") is not None:
        payload["model_version"] = require_non_empty_str(args["model_version"], "model_version")
    return payload


def build_segment_payload(args: dict[str, Any]) -> dict[str, Any]:
    ref = validate_input_ref(
        args.get("input"),
        field="input",
        kind="model",
        allow_file_token=True,
        allow_url=True,
        allow_task_id=True,
        allow_file_path=True,
    )
    raw_mv = args.get("model_version")
    if raw_mv is None:
        model_version = DEFAULT_SEGMENT_MODEL
    else:
        mv_str = require_non_empty_str(raw_mv, "model_version").lower()
        if mv_str in {"v1", "v1.0", "v1.0-20250506"}:
            raise ToolInputError("Segmentation model v1.0-20250506 retired on 2026-12-01 (API code 2015); use v2.0-20260430")
        model_version = SEGMENT_MODEL_ALIASES.get(mv_str)
        if model_version is None:
            raise ToolInputError(
                f"Unsupported segment model_version {raw_mv!r}; allowed: v2.0-20260430"
            )
    payload: dict[str, Any] = {"input": ref, "model_version": model_version}
    if args.get("segmentation_granularity") is not None:
        granularity = require_non_empty_str(args["segmentation_granularity"], "segmentation_granularity").lower()
        if granularity not in SEGMENT_GRANULARITIES:
            raise ToolInputError("segmentation_granularity must be simple, balanced or detailed")
        payload["segmentation_granularity"] = granularity
    split = optional_bool(args.get("split_by_connectivity"), "split_by_connectivity")
    if split is not None:
        payload["split_by_connectivity"] = split
    if args.get("ref_image") is not None:
        payload["ref_image"] = _validate_texture_image(args["ref_image"], "ref_image")
    return payload


def build_mesh_complete_payload(args: dict[str, Any]) -> dict[str, Any]:
    ref = validate_input_ref(
        args.get("input"),
        field="input",
        kind="model",
        allow_file_token=False,
        allow_url=False,
        allow_task_id=True,
        allow_file_path=False,
    )
    mode = require_non_empty_str(args.get("completion_mode") or "ai_completion", "completion_mode").lower()
    if mode not in COMPLETION_MODES:
        raise ToolInputError(
            f"Invalid completion_mode {mode!r}; allowed: {', '.join(sorted(COMPLETION_MODES))}"
        )
    payload: dict[str, Any] = {
        "input": ref,
        "completion_mode": mode,
    }
    part_names = optional_str_list(args.get("part_names"), "part_names")
    if part_names is not None:
        payload["part_names"] = part_names
    return payload


def build_smart_segment_payload(args: dict[str, Any]) -> dict[str, Any]:
    seg_type = require_non_empty_str(args.get("seg_type"), "seg_type").lower()
    if seg_type not in SMART_SEGMENT_TYPES:
        raise ToolInputError(f"Invalid seg_type {seg_type!r}; allowed: model, image")

    # The V3 API accepts successful tasks owned by the same API key.
    ref = validate_input_ref(
        args.get("input"),
        field="input",
        kind="model" if seg_type == "model" else "image",
        allow_file_token=True,
        allow_url=True,
        allow_task_id=True,
        allow_file_path=True,
    )

    granularity = require_non_empty_str(args.get("granularity") or "medium", "granularity").lower()
    if granularity not in SMART_SEGMENT_GRANULARITIES:
        raise ToolInputError(
            f"Invalid granularity {granularity!r}; allowed: {', '.join(sorted(SMART_SEGMENT_GRANULARITIES))}"
        )

    payload: dict[str, Any] = {
        "input": ref,
        "seg_type": seg_type,
        "granularity": granularity,
    }
    if args.get("hint") is not None:
        payload["hint"] = require_non_empty_str(args["hint"], "hint")
    if seg_type == "model" and "file_path" in ref and Path(ref["file_path"]).suffix.lower() != ".glb":
        raise ToolInputError("smart_segment with seg_type='model' requires GLB; convert the model to GLB first")

    raw_transform = args.get("transform")
    if seg_type == "model" and raw_transform is None:
        raise ToolInputError("smart_segment with seg_type='model' requires 'transform' (16 finite floats)")
    if raw_transform is not None:
        if not isinstance(raw_transform, list) or len(raw_transform) != 16:
            raise ToolInputError("transform must be a list of exactly 16 finite floats")
        floats: list[float] = []
        for idx, val in enumerate(raw_transform):
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ToolInputError(f"transform[{idx}] must be a finite number")
            num = float(val)
            if not math.isfinite(num):
                raise ToolInputError(f"transform[{idx}] must be finite")
            floats.append(num)
        payload["transform"] = floats

    return payload


def build_rig_check_payload(args: dict[str, Any]) -> dict[str, Any]:
    ref = validate_input_ref(
        args.get("input"),
        field="input",
        kind="model",
        allow_file_token=True,
        allow_url=True,
        allow_task_id=True,
        allow_file_path=True,
    )
    return {"input": ref}


def build_rig_payload(args: dict[str, Any]) -> dict[str, Any]:
    ref = validate_input_ref(
        args.get("input"),
        field="input",
        kind="model",
        allow_file_token=True,
        allow_url=True,
        allow_task_id=True,
        allow_file_path=True,
    )
    raw_mv = args.get("model_version")
    if raw_mv is None:
        model_version = DEFAULT_RIG_MODEL
    else:
        mv_str = require_non_empty_str(raw_mv, "model_version").lower()
        model_version = RIG_MODEL_ALIASES.get(mv_str)
        if model_version is None:
            raise ToolInputError(
                f"Unsupported rig model_version {raw_mv!r}; allowed: v3.0-20260909, v2.5-20260210, v1.0-20240301"
            )

    payload: dict[str, Any] = {
        "input": ref,
        "model_version": model_version,
    }

    if args.get("rig_type") is not None:
        rt = require_non_empty_str(args["rig_type"], "rig_type").lower()
        if rt not in RIG_TYPES:
            raise ToolInputError(f"Invalid rig_type {rt!r}; allowed: {', '.join(sorted(RIG_TYPES))}")
        payload["rig_type"] = rt

    if args.get("spec") is not None:
        spec = require_non_empty_str(args["spec"], "spec").lower()
        if spec not in RIG_SPECS:
            raise ToolInputError(f"Invalid spec {spec!r}; allowed: {', '.join(sorted(RIG_SPECS))}")
        payload["spec"] = spec
    rig_type = payload.get("rig_type", "biped")
    if model_version == "v1.0-20240301" and rig_type != "biped":
        raise ToolInputError("Rig model v1.0-20240301 only supports biped; use v3.0-20260909 for other rig types")
    if rig_type == "others" and model_version != DEFAULT_RIG_MODEL:
        raise ToolInputError("rig_type=others requires v3.0-20260909")
    if "spec" in payload and rig_type != "biped":
        raise ToolInputError("spec only applies to rig_type=biped; omit it for creature rigs")
    if payload.get("spec") in {"actorcore", "unity", "unreal", "vrm"} and model_version == "v1.0-20240301":
        raise ToolInputError("actorcore/unity/unreal/vrm specifications require v3.0-20260909 (or the v2.5 biped route)")

    if args.get("out_format") is not None:
        fmt = require_non_empty_str(args["out_format"], "out_format").lower()
        if fmt not in ANIM_OUT_FORMATS:
            raise ToolInputError(f"Invalid out_format {fmt!r}; allowed: glb, fbx")
        payload["out_format"] = fmt

    return payload


def build_retarget_payload(args: dict[str, Any]) -> dict[str, Any]:
    ref = validate_input_ref(
        args.get("input"),
        field="input",
        kind="model",
        allow_file_token=False,
        allow_url=False,
        allow_task_id=True,
        allow_file_path=False,
    )
    animation = args.get("animation")
    animations = args.get("animations")
    if animation is not None and animations is not None:
        raise ToolInputError("Specify either 'animation' or 'animations', not both")
    if animation is None and animations is None:
        raise ToolInputError("Provide either 'animation' (string) or 'animations' (list of 1 to 5 strings)")

    payload: dict[str, Any] = {"input": ref}
    if animation is not None:
        payload["animation"] = require_non_empty_str(animation, "animation")
    else:
        payload["animations"] = optional_str_list(animations, "animations", min_len=1, max_len=5)

    if args.get("out_format") is not None:
        fmt = require_non_empty_str(args["out_format"], "out_format").lower()
        if fmt not in ANIM_OUT_FORMATS:
            raise ToolInputError(f"Invalid out_format {fmt!r}; allowed: glb, fbx")
        payload["out_format"] = fmt

    for bool_key in ("animate_in_place", "export_with_geometry", "bake_animation"):
        val = optional_bool(args.get(bool_key), bool_key)
        if val is not None:
            payload[bool_key] = val

    return payload


def validate_task_list_ids(raw_ids: Any) -> list[str]:
    ids = optional_str_list(raw_ids, "task_ids", min_len=1, max_len=MAX_TASK_LIST_IDS)
    if ids is None:
        raise ToolInputError("task_ids is required and must be a non-empty list of up to 100 task IDs")
    return ids
