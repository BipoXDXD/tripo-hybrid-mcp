"""Free, offline MCP inspection and aggregate comparison of local GLB metadata."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tripo_studio_mcp.glb_inspection import inspect_glb
from tripo_studio_mcp.protocol import ToolDefinition, ToolInputError


_MAP_TYPES = ("base_color", "metallic_roughness", "normal", "occlusion", "emissive")
_COMPARISON_LIMITATIONS = [
    "Comparison uses aggregate declared metadata, without matching materials, meshes, joints or animations between files.",
    "Image dimensions come from embedded headers; larger dimensions do not establish better visual quality or preservation of PBR maps.",
    "No rendering, external resource loading, geometry decoding or visual quality assessment is performed.",
]


def validate_inspection_arguments(args: dict[str, Any]) -> dict[str, str]:
    """Validate syntax only; cost planning must not read or resolve either path."""
    if not isinstance(args, dict):
        raise ToolInputError("tripo_inspect_model arguments must be an object")
    if set(args) - {"file_path", "compare_to_file_path"}:
        raise ToolInputError("tripo_inspect_model accepts only file_path and optional compare_to_file_path")
    if "file_path" not in args:
        raise ToolInputError("file_path is required")
    validated = {}
    for field, value in args.items():
        if not isinstance(value, str) or not value or value != value.strip():
            raise ToolInputError(f"{field} must be a nonempty, unpadded string")
        if any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise ToolInputError(f"{field} must not contain control characters")
        path = Path(value)
        if not path.is_absolute() or value.startswith(("//", "\\\\")) or path.suffix.lower() != ".glb":
            raise ToolInputError(f"{field} must be an absolute local .glb file path")
        validated[field] = value
    return validated


def _delta(current: int, baseline: int) -> dict[str, int]:
    return {"baseline": baseline, "current": current, "delta": current - baseline}


def _section_deltas(
    current: dict[str, Any], baseline: dict[str, Any], fields: tuple[str, ...]
) -> dict[str, dict[str, int]]:
    return {field: _delta(current[field], baseline[field]) for field in fields}


def _image_resolutions(inspection: dict[str, Any]) -> dict[str, Any]:
    images = inspection["images"]
    dimensions = sorted(
        images["dimension_counts"],
        key=lambda item: (item["mime_type"], item["width"], item["height"]),
    )
    return {
        "dimensions": dimensions,
        "unknown_dimensions_count": images["unknown_dimensions_count"],
        "dimensions_truncated": images.get("dimension_counts_truncated", False),
    }


def _compare_inspections(current: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    counts = _section_deltas(
        current["materials"]["map_presence_counts"], baseline["materials"]["map_presence_counts"], _MAP_TYPES
    )
    decreased = [slot for slot, values in counts.items() if values["delta"] < 0]
    lost = [slot for slot in decreased if counts[slot]["current"] == 0]
    baseline_resolutions = _image_resolutions(baseline)
    current_resolutions = _image_resolutions(current)
    warnings = []
    if decreased:
        warnings.append("PBR map presence counts decreased for: " + ", ".join(decreased) + ".")
    if lost:
        warnings.append("Previously present PBR map types are absent in the current file: " + ", ".join(lost) + ".")
    resolution_comparison_complete = not (
        current_resolutions["dimensions_truncated"] or baseline_resolutions["dimensions_truncated"]
    )
    if not resolution_comparison_complete:
        warnings.append("Image resolution histograms are truncated; whether all resolutions changed is unknown.")
    return {
        "basis": "aggregate_declared_metadata",
        "direction": "current_minus_baseline",
        "geometry": _section_deltas(
            current["meshes"], baseline["meshes"],
            ("count", "primitive_count", "declared_vertex_count", "declared_index_count", "declared_triangle_count"),
        ),
        "material_count": _delta(current["materials"]["count"], baseline["materials"]["count"]),
        "pbr_maps": {"counts": counts, "decreased_map_types": decreased, "lost_map_types": lost},
        "image_count": _delta(current["images"]["count"], baseline["images"]["count"]),
        "image_resolutions": {
            "baseline": baseline_resolutions,
            "current": current_resolutions,
            "changed": current_resolutions != baseline_resolutions if resolution_comparison_complete else None,
        },
        "rigging": _section_deltas(
            current["skins"], baseline["skins"], ("count", "joint_reference_count", "unique_joint_count")
        ),
        "animations": _section_deltas(current["animations"], baseline["animations"], ("count", "channel_count")),
        "warnings": warnings,
        "limitations": list(_COMPARISON_LIMITATIONS),
    }


def build_inspection_tool() -> ToolDefinition:
    """Build the local tool without clients, credentials or network dependencies."""
    def run(args: dict[str, Any]) -> dict[str, Any]:
        validated = validate_inspection_arguments(args)
        current = inspect_glb(validated["file_path"])
        result = {
            "origin": "local",
            "billing_source": "none",
            "credits_consumed": 0,
            "inspection": current,
        }
        if "compare_to_file_path" in validated:
            baseline = inspect_glb(validated["compare_to_file_path"])
            result["baseline"] = baseline
            result["comparison"] = _compare_inspections(current, baseline)
        return result

    return ToolDefinition(
        name="tripo_inspect_model",
        description=(
            "FREE, offline, local and read-only: inspect an existing GLB's declared geometry, PBR map presence, "
            "embedded image dimensions, skins, animation metadata and compression. Optionally compare aggregate "
            "metadata with another local GLB and warn when map types disappear. Does not render, decode compressed "
            "geometry, load external resources, use credentials, spend credits or rank visual quality."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "Absolute path to an existing local .glb file to inspect."},
                "compare_to_file_path": {
                    "type": "string",
                    "description": "Optional absolute path to a local .glb baseline; deltas are inspected file minus baseline.",
                },
            },
            "required": ["file_path"],
            "additionalProperties": False,
        },
        handler=run,
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
