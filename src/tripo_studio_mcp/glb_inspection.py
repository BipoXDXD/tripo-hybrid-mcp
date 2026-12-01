"""Bounded, read-only GLB metadata inspection using only the standard library.

This is deliberately not a renderer, geometry decoder or full glTF validator.
No resource named by the document is opened and no document strings are echoed.
"""

from __future__ import annotations

import base64
from collections import Counter
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import struct
from typing import Any, BinaryIO

from tripo_studio_mcp.protocol import ToolInputError

MAX_GLB_BYTES = 512 * 1024 * 1024
MAX_JSON_BYTES = 16 * 1024 * 1024
MAX_JSON_TOKENS = 100_000
MAX_JSON_DEPTH = 64
MAX_OUTPUT_ITEMS = 200
MAX_IMAGE_HEADER_BYTES = 1024 * 1024
MAX_IMAGE_HEADER_TOTAL_BYTES = 16 * 1024 * 1024
_UINT32_MAX = (1 << 32) - 1
_JSON_CHUNK = 0x4E4F534A
_BIN_CHUNK = 0x004E4942
_COMPONENT_BYTES = {5120: 1, 5121: 1, 5122: 2, 5123: 2, 5125: 4, 5126: 4}
_COMPONENTS = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4,
               "MAT2": 4, "MAT3": 9, "MAT4": 16}
_MODES = ("POINTS", "LINES", "LINE_LOOP", "LINE_STRIP", "TRIANGLES",
          "TRIANGLE_STRIP", "TRIANGLE_FAN")
_COMPRESSION = frozenset({"KHR_draco_mesh_compression", "EXT_meshopt_compression"})
_KNOWN_EXTENSIONS = _COMPRESSION | frozenset({
    "KHR_mesh_quantization", "KHR_texture_basisu", "EXT_texture_webp",
    "MSFT_texture_dds", "KHR_texture_transform", "KHR_materials_unlit",
    "KHR_materials_pbrSpecularGlossiness", "KHR_materials_clearcoat",
    "KHR_materials_transmission", "KHR_materials_volume", "KHR_materials_ior",
    "KHR_materials_sheen", "KHR_materials_specular", "KHR_materials_emissive_strength",
    "KHR_materials_iridescence", "KHR_materials_anisotropy", "KHR_lights_punctual",
})
_ARRAYS = ("buffers", "bufferViews", "accessors", "meshes", "materials", "images",
           "textures", "samplers", "nodes", "skins", "animations", "scenes", "cameras")
_LIMITATIONS = [
    "Metadata inspection only; this is not full glTF conformance validation.",
    "Vertex and index counts are declared accessor counts, summed per primitive; vertices are not deduplicated and scene instances are not expanded.",
    "Triangle counts follow primitive modes and include possible degenerate triangles; index values and geometry are not decoded.",
    "Texture slots indicate declared map presence, not correct UVs, material appearance or visual quality.",
    "Image dimensions come from bounded PNG/JPEG headers, without pixel decoding or complete image validation; unsupported or unavailable headers remain unknown.",
    "Animation durations use declared input accessor bounds when available, not decoded keyframes; actual rig deformation is not verified.",
    "Compression is not decoded. Topology, watertightness, manifoldness and visual quality are not assessed.",
    "No external resource is resolved; names, URIs, extras and arbitrary extension values are omitted.",
]


def _invalid(message: str = "Invalid GLB metadata") -> None:
    raise ToolInputError(message)


def _object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        _invalid("GLB metadata object has an invalid type")
    return value


def _array(value: Any) -> list[Any]:
    if not isinstance(value, list):
        _invalid("GLB metadata array has an invalid type")
    return value


def _integer(value: Any, minimum: int = 0, maximum: int = _UINT32_MAX) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        _invalid("GLB metadata integer is invalid or out of range")
    return value


def _index(value: Any, collection: list[Any]) -> int:
    return _integer(value, maximum=len(collection) - 1)


def _extensions(obj: dict[str, Any]) -> dict[str, Any]:
    return _object(obj.get("extensions", {}))


def _number(value: Any) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        _invalid("GLB metadata number must be finite")
    return value


def _read_exact(handle: BinaryIO, size: int) -> bytes:
    value = handle.read(size)
    if len(value) != size:
        _invalid("GLB file is truncated")
    return value


def _check_json_budget(data: bytes) -> None:
    # Count tokens before creating Python containers. Ignored names/extras are
    # subject to the same limits as metadata used in the report.
    quoted = escaped = False
    depth = tokens = 0
    for byte in data:
        if quoted:
            if escaped:
                escaped = False
            elif byte == 0x5C:
                escaped = True
            elif byte == 0x22:
                quoted = False
        elif byte == 0x22:
            quoted = True
        elif byte in (0x7B, 0x5B):
            depth += 1
            tokens += 1
            if depth > MAX_JSON_DEPTH:
                _invalid("GLB JSON exceeds the nesting limit")
        elif byte in (0x7D, 0x5D):
            depth -= 1
        elif byte in (0x2C, 0x3A):
            tokens += 1
        if tokens > MAX_JSON_TOKENS:
            _invalid("GLB JSON exceeds the structural item limit")


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            _invalid("GLB JSON contains duplicate object keys")
        result[key] = value
    return result


def _read_document(handle: BinaryIO, file_size: int) -> tuple[dict[str, Any], int | None, int]:
    magic, version, declared_size = struct.unpack("<4sII", _read_exact(handle, 12))
    if magic != b"glTF" or version != 2:
        _invalid("Only binary glTF (GLB) version 2 is supported")
    if declared_size != file_size:
        _invalid("GLB declared length does not match the local file")
    position, chunk_index = 12, 0
    document: dict[str, Any] | None = None
    binary_offset, binary_length = None, 0
    while position < file_size:
        if file_size - position < 8:
            _invalid("GLB chunk header is truncated")
        length, kind = struct.unpack("<II", _read_exact(handle, 8))
        position += 8
        if length % 4 or length > file_size - position:
            _invalid("GLB chunk length is invalid or exceeds the file")
        if chunk_index == 0 and kind != _JSON_CHUNK:
            _invalid("The first GLB chunk must contain JSON")
        if kind == _JSON_CHUNK:
            if document is not None or chunk_index != 0:
                _invalid("GLB must contain exactly one first JSON chunk")
            if not length or length > MAX_JSON_BYTES:
                _invalid("GLB JSON chunk is empty or exceeds 16 MiB")
            data = _read_exact(handle, length)
            _check_json_budget(data)
            document = _object(json.loads(data.decode("utf-8"), object_pairs_hook=_json_object,
                                          parse_constant=lambda _: _invalid("GLB JSON contains a non-finite value")))
        elif kind == _BIN_CHUNK:
            if binary_offset is not None or chunk_index != 1:
                _invalid("GLB BIN chunk must occur at most once, immediately after JSON")
            binary_offset, binary_length = position, length
            handle.seek(length, os.SEEK_CUR)
        else:
            # Unknown chunk types are ignored, as required by GLB 2.
            handle.seek(length, os.SEEK_CUR)
        position += length
        chunk_index += 1
    if document is None:
        _invalid("GLB has no JSON chunk")
    return document, binary_offset, binary_length


def _element_size(accessor: dict[str, Any]) -> int:
    size = _COMPONENT_BYTES[accessor["componentType"]]
    kind = accessor["type"]
    if kind.startswith("MAT"):
        columns = int(kind[-1])
        return columns * ((columns * size + 3) // 4 * 4)
    return _COMPONENTS[kind] * size


def _validate_storage(document: dict[str, Any], binary_length: int, has_bin: bool) -> tuple[list[dict[str, Any]], set[int]]:
    buffers, views, accessors = (document[key] for key in ("buffers", "bufferViews", "accessors"))
    virtual: set[int] = set()
    for index, buffer in enumerate(buffers):
        _integer(buffer.get("byteLength"), minimum=1)
        if "uri" in buffer:
            _invalid("Buffer URIs are not supported; inspection never resolves external resources")
        fallback = _extensions(buffer).get("EXT_meshopt_compression")
        if fallback is not None:
            fallback = _object(fallback)
            if fallback.get("fallback") is not True:
                _invalid("Invalid meshopt fallback buffer metadata")
            virtual.add(index)
        elif index != 0 or not has_bin or not 0 <= binary_length - buffer["byteLength"] <= 3:
            _invalid("GLB buffer does not match its embedded BIN chunk")
    compressed_views: set[int] = set()
    for index, view in enumerate(views):
        buffer_index = _index(view.get("buffer"), buffers)
        offset = _integer(view.get("byteOffset", 0))
        length = _integer(view.get("byteLength"), minimum=1)
        if offset + length > buffers[buffer_index]["byteLength"]:
            _invalid("GLB bufferView range exceeds its buffer")
        if "byteStride" in view:
            stride = _integer(view["byteStride"], minimum=4, maximum=252)
            if stride % 4:
                _invalid("GLB bufferView stride is not aligned")
        if "target" in view and view["target"] not in (34962, 34963):
            _invalid("GLB bufferView target is invalid")
        compression = _extensions(view).get("EXT_meshopt_compression")
        if buffer_index in virtual and compression is None:
            _invalid("Virtual meshopt bufferView lacks compression metadata")
        if compression is not None:
            compressed_views.add(index)
            compression = _object(compression)
            source = _index(compression.get("buffer"), buffers)
            start = _integer(compression.get("byteOffset", 0))
            amount = _integer(compression.get("byteLength"), minimum=1)
            stride = _integer(compression.get("byteStride"), minimum=1, maximum=256)
            count = _integer(compression.get("count"), minimum=1)
            if source in virtual or start + amount > buffers[source]["byteLength"]:
                _invalid("Meshopt compressed data range exceeds its embedded buffer")
            if stride * count != length:
                _invalid("Meshopt decoded length metadata is inconsistent")
            if compression.get("mode") not in ("ATTRIBUTES", "TRIANGLES", "INDICES"):
                _invalid("Meshopt compression mode metadata is invalid")
            if compression.get("filter", "NONE") not in ("NONE", "OCTAHEDRAL", "QUATERNION", "EXPONENTIAL"):
                _invalid("Meshopt compression filter metadata is invalid")
    for accessor in accessors:
        component = _integer(accessor.get("componentType"))
        kind = accessor.get("type")
        if component not in _COMPONENT_BYTES or not isinstance(kind, str) or kind not in _COMPONENTS:
            _invalid("GLB accessor component or element type is invalid")
        count = _integer(accessor.get("count"), minimum=1)
        offset = _integer(accessor.get("byteOffset", 0))
        if "normalized" in accessor and not isinstance(accessor["normalized"], bool):
            _invalid("GLB accessor normalized flag must be boolean")
        if component == 5126 and accessor.get("normalized", False):
            _invalid("Floating-point accessors cannot be normalized")
        size, width = _COMPONENT_BYTES[component], _element_size(accessor)
        if "bufferView" in accessor:
            view = views[_index(accessor["bufferView"], views)]
            stride = view.get("byteStride", width)
            if stride < width or offset % size or (view.get("byteOffset", 0) + offset) % size:
                _invalid("GLB accessor alignment or stride is invalid")
            if offset + (count - 1) * stride + width > view["byteLength"]:
                _invalid("GLB accessor range exceeds its bufferView")
        elif offset:
            _invalid("GLB accessor offset requires a bufferView")
        for bound in ("min", "max"):
            if bound in accessor:
                values = _array(accessor[bound])
                if len(values) != _COMPONENTS[kind]:
                    _invalid("GLB accessor bounds have an invalid element count")
                for value in values:
                    _number(value)
        if "min" in accessor and "max" in accessor:
            if any(low > high for low, high in zip(accessor["min"], accessor["max"])):
                _invalid("GLB accessor minimum exceeds its maximum")
        if "sparse" in accessor:
            sparse = _object(accessor["sparse"])
            sparse_count = _integer(sparse.get("count"), minimum=1, maximum=count)
            for key in ("indices", "values"):
                item = _object(sparse.get(key))
                view = views[_index(item.get("bufferView"), views)]
                start = _integer(item.get("byteOffset", 0))
                element = width
                if key == "indices":
                    comp = _integer(item.get("componentType"))
                    if comp not in (5121, 5123, 5125):
                        _invalid("GLB sparse index component type is invalid")
                    element = _COMPONENT_BYTES[comp]
                if "byteStride" in view or start + sparse_count * element > view["byteLength"]:
                    _invalid("GLB sparse accessor range or stride is invalid")
    return views, compressed_views


def _validate_references(document: dict[str, Any]) -> None:
    for node in document["nodes"]:
        for key, target in (("mesh", "meshes"), ("skin", "skins"), ("camera", "cameras")):
            if key in node:
                _index(node[key], document[target])
        if "children" in node:
            for child in _array(node["children"]):
                _index(child, document["nodes"])
    for scene in document["scenes"]:
        for node in _array(scene.get("nodes", [])):
            _index(node, document["nodes"])
    if "scene" in document:
        _index(document["scene"], document["scenes"])
    for texture in document["textures"]:
        if "source" in texture:
            _index(texture["source"], document["images"])
        if "sampler" in texture:
            _index(texture["sampler"], document["samplers"])
        for key in ("KHR_texture_basisu", "EXT_texture_webp", "MSFT_texture_dds"):
            extension = _extensions(texture).get(key)
            if extension is not None:
                _index(_object(extension).get("source"), document["images"])


def _mesh_report(document: dict[str, Any], compressed_views: set[int]) -> tuple[dict[str, Any], set[str]]:
    accessors, views = document["accessors"], document["bufferViews"]
    items: list[dict[str, Any]] = []
    count = vertices = indices = triangles = 0
    found_compression: set[str] = set()
    for mesh_index, mesh in enumerate(document["meshes"]):
        primitives = _array(mesh.get("primitives"))
        if not primitives:
            _invalid("GLB mesh must contain at least one primitive")
        for primitive_index, primitive in enumerate(primitives):
            primitive = _object(primitive)
            attributes = _object(primitive.get("attributes"))
            if not attributes:
                _invalid("GLB primitive must declare vertex attributes")
            attribute_accessors = [accessors[_index(index, accessors)] for index in attributes.values()]
            vertex_count = attribute_accessors[0]["count"]
            if any(accessor["count"] != vertex_count for accessor in attribute_accessors):
                _invalid("GLB primitive vertex attribute counts are inconsistent")
            mode = _integer(primitive.get("mode", 4), maximum=6)
            index_count = None
            if "indices" in primitive:
                accessor = accessors[_index(primitive["indices"], accessors)]
                if accessor["type"] != "SCALAR" or accessor["componentType"] not in (5121, 5123, 5125) or accessor.get("normalized", False):
                    _invalid("GLB primitive index accessor is invalid")
                index_count = accessor["count"]
            material = _index(primitive["material"], document["materials"]) if "material" in primitive else None
            for target in _array(primitive.get("targets", [])):
                for value in _object(target).values():
                    accessor = accessors[_index(value, accessors)]
                    if accessor["count"] != vertex_count:
                        _invalid("GLB morph target vertex count is inconsistent")
            compressed = any(accessor.get("bufferView") in compressed_views for accessor in attribute_accessors)
            if "indices" in primitive:
                compressed |= accessors[primitive["indices"]].get("bufferView") in compressed_views
            if compressed:
                found_compression.add("EXT_meshopt_compression")
            draco = _extensions(primitive).get("KHR_draco_mesh_compression")
            if draco is not None:
                draco = _object(draco)
                _index(draco.get("bufferView"), views)
                for value in _object(draco.get("attributes")).values():
                    _integer(value)
                compressed = True
                found_compression.add("KHR_draco_mesh_compression")
            element_count = vertex_count if index_count is None else index_count
            triangle_count = element_count // 3 if mode == 4 else max(element_count - 2, 0) if mode in (5, 6) else 0
            texcoords: list[int] = []
            for name, index in attributes.items():
                if re.fullmatch(r"TEXCOORD_[0-9]{1,5}", name):
                    if accessors[index]["type"] != "VEC2":
                        _invalid("GLB texture coordinate accessor must be VEC2")
                    texcoords.append(int(name[9:]))
            count += 1
            vertices += vertex_count
            indices += index_count or 0
            triangles += triangle_count
            if len(items) < MAX_OUTPUT_ITEMS:
                items.append({"mesh_index": mesh_index, "primitive_index": primitive_index,
                              "mode": mode, "mode_name": _MODES[mode], "vertex_count": vertex_count,
                              "index_count": index_count, "triangle_count": triangle_count,
                              "texcoord_sets": sorted(texcoords), "material_index": material,
                              "compressed": compressed})
    return {"count": len(document["meshes"]), "primitive_count": count,
            "declared_vertex_count": vertices, "declared_index_count": indices,
            "declared_triangle_count": triangles, "primitives": items,
            "primitives_truncated": count > len(items)}, found_compression


def _material_report(document: dict[str, Any]) -> dict[str, Any]:
    counts = dict.fromkeys(("base_color", "metallic_roughness", "normal", "occlusion", "emissive"), 0)
    for material in document["materials"]:
        pbr = _object(material.get("pbrMetallicRoughness", {}))
        for name, owner, key in (("base_color", pbr, "baseColorTexture"),
                                 ("metallic_roughness", pbr, "metallicRoughnessTexture"),
                                 ("normal", material, "normalTexture"),
                                 ("occlusion", material, "occlusionTexture"),
                                 ("emissive", material, "emissiveTexture")):
            if key in owner:
                info = _object(owner[key])
                _index(info.get("index"), document["textures"])
                if "texCoord" in info:
                    _integer(info["texCoord"])
                counts[name] += 1
    return {"count": len(document["materials"]), "map_presence_counts": counts}


def _image_dimensions(data: bytes, mime: str) -> tuple[int, int] | None:
    if mime == "image/png":
        if len(data) >= 33 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[8:16] == b"\x00\x00\x00\rIHDR":
            width, height = struct.unpack(">II", data[16:24])
            if 0 < width <= 0x7FFFFFFF and 0 < height <= 0x7FFFFFFF:
                return width, height
        return None
    if mime != "image/jpeg" or not data.startswith(b"\xff\xd8"):
        return None
    position = 2
    while position < len(data):
        if data[position] != 0xFF:
            return None
        while position < len(data) and data[position] == 0xFF:
            position += 1
        if position >= len(data):
            return None
        marker = data[position]
        position += 1
        if marker in (0xD9, 0xDA):
            return None
        if marker == 0x01 or 0xD0 <= marker <= 0xD8:
            continue
        if position + 2 > len(data):
            return None
        length = int.from_bytes(data[position:position + 2], "big")
        if length < 2 or position + length > len(data):
            return None
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            if length < 8:
                return None
            height, width = struct.unpack(">HH", data[position + 3:position + 7])
            components = data[position + 7]
            if width and height and components and length == 8 + 3 * components:
                return width, height
            return None
        position += length
    return None


def _image_report(document: dict[str, Any], handle: BinaryIO, binary_offset: int | None,
                  compressed_views: set[int]) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    dimensions: Counter[tuple[str, int, int]] = Counter()
    unknown, budget = 0, MAX_IMAGE_HEADER_TOTAL_BYTES
    for index, image in enumerate(document["images"]):
        mime = image.get("mimeType")
        if mime is not None and not isinstance(mime, str):
            _invalid("GLB image MIME type must be a string")
        data = b""
        if "uri" in image:
            if "bufferView" in image:
                _invalid("GLB image must not declare both URI and bufferView")
            uri = image["uri"]
            if not isinstance(uri, str):
                _invalid("GLB image URI must be a string")
            match = re.match(r"data:(image/(?:png|jpeg));base64,", uri)
            if not match:
                _invalid("External or unsupported image URIs are not resolved by GLB inspection")
            if mime is not None and mime != match[1]:
                _invalid("GLB image URI and MIME type disagree")
            mime = match[1]
            limit = min(MAX_IMAGE_HEADER_BYTES, budget)
            # Decode only a multiple-of-four prefix, never a whole large image.
            encoded = uri[match.end():match.end() + ((limit + 2) // 3 * 4)]
            try:
                data = base64.b64decode(encoded, validate=True)[:limit]
            except (ValueError, base64.binascii.Error):
                _invalid("GLB embedded image data URI is invalid")
        elif "bufferView" in image:
            view_index = _index(image["bufferView"], document["bufferViews"])
            view = document["bufferViews"][view_index]
            if mime is None:
                _invalid("GLB embedded image must declare a MIME type")
            if view["buffer"] == 0 and view_index not in compressed_views and binary_offset is not None and mime in ("image/png", "image/jpeg"):
                limit = min(view["byteLength"], MAX_IMAGE_HEADER_BYTES, budget)
                handle.seek(binary_offset + view.get("byteOffset", 0))
                data = _read_exact(handle, min(limit, 33 if mime == "image/png" else 4096))
                # Most JPEG SOF markers are near the start. Grow only when
                # needed, so many large textures do not consume the header
                # budget merely because their pixel payloads are large.
                while (mime == "image/jpeg" and data.startswith(b"\xff\xd8")
                       and _image_dimensions(data, mime) is None and len(data) < limit):
                    data += _read_exact(handle, min(limit - len(data), max(4096, len(data))))
        else:
            _invalid("GLB image must declare an embedded resource")
        budget -= len(data)
        safe_mime = mime if mime in ("image/png", "image/jpeg") else "other"
        size = _image_dimensions(data, safe_mime)
        if size is None:
            unknown += 1
        else:
            dimensions[(safe_mime, size[0], size[1])] += 1
        if len(items) < MAX_OUTPUT_ITEMS:
            items.append({"image_index": index, "mime_type": safe_mime,
                          "width": size[0] if size else None, "height": size[1] if size else None,
                          "dimensions_status": "header" if size else "unknown"})
    histogram = [{"mime_type": mime, "width": width, "height": height, "count": count}
                 for (mime, width, height), count in sorted(dimensions.items())[:MAX_OUTPUT_ITEMS]]
    return {"count": len(document["images"]), "items": items,
            "items_truncated": len(document["images"]) > len(items),
            "dimension_counts": histogram, "dimension_counts_truncated": len(dimensions) > len(histogram),
            "unknown_dimensions_count": unknown}


def _skin_report(document: dict[str, Any]) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    references = 0
    unique: set[int] = set()
    for index, skin in enumerate(document["skins"]):
        joints = _array(skin.get("joints"))
        if not joints:
            _invalid("GLB skin must declare joints")
        for joint in joints:
            _index(joint, document["nodes"])
            unique.add(joint)
        if len(set(joints)) != len(joints):
            _invalid("GLB skin contains duplicate joint indices")
        if "skeleton" in skin:
            _index(skin["skeleton"], document["nodes"])
        if "inverseBindMatrices" in skin:
            accessor = document["accessors"][_index(skin["inverseBindMatrices"], document["accessors"])]
            if accessor["type"] != "MAT4" or accessor["componentType"] != 5126 or accessor["count"] < len(joints):
                _invalid("GLB inverse bind matrix accessor is invalid")
        references += len(joints)
        if len(items) < MAX_OUTPUT_ITEMS:
            items.append({"skin_index": index, "joint_count": len(joints)})
    return {"count": len(document["skins"]), "joint_reference_count": references,
            "unique_joint_count": len(unique), "items": items,
            "items_truncated": len(document["skins"]) > len(items)}


def _animation_report(document: dict[str, Any]) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    total_channels = 0
    for index, animation in enumerate(document["animations"]):
        samplers = _array(animation.get("samplers"))
        channels = _array(animation.get("channels"))
        if not samplers or not channels:
            _invalid("GLB animation must declare channels and samplers")
        bounds: list[tuple[int | float, int | float] | None] = []
        for sampler in samplers:
            sampler = _object(sampler)
            input_accessor = document["accessors"][_index(sampler.get("input"), document["accessors"])]
            _index(sampler.get("output"), document["accessors"])
            if input_accessor["type"] != "SCALAR" or input_accessor["componentType"] != 5126:
                _invalid("GLB animation input accessor must contain scalar floats")
            if sampler.get("interpolation", "LINEAR") not in ("LINEAR", "STEP", "CUBICSPLINE"):
                _invalid("GLB animation interpolation is invalid")
            bound = None
            if "min" in input_accessor and "max" in input_accessor:
                low, high = input_accessor["min"][0], input_accessor["max"][0]
                if low < 0:
                    _invalid("GLB animation input bounds must be nonnegative")
                bound = (low, high)
            bounds.append(bound)
        used_bounds = []
        for channel in channels:
            channel = _object(channel)
            sampler_index = _index(channel.get("sampler"), samplers)
            target = _object(channel.get("target"))
            if "node" in target:
                _index(target["node"], document["nodes"])
            if target.get("path") not in ("translation", "rotation", "scale", "weights"):
                _invalid("GLB animation target path is unsupported")
            used_bounds.append(bounds[sampler_index])
        duration = None
        if all(bound is not None for bound in used_bounds):
            duration = max(bound[1] for bound in used_bounds) - min(bound[0] for bound in used_bounds)
            if not math.isfinite(duration):
                _invalid("GLB animation duration bounds are invalid")
        total_channels += len(channels)
        if len(items) < MAX_OUTPUT_ITEMS:
            items.append({"animation_index": index, "channel_count": len(channels),
                          "duration_seconds": duration,
                          "duration_source": "accessor_bounds" if duration is not None else "unknown"})
    return {"count": len(document["animations"]), "channel_count": total_channels,
            "items": items, "items_truncated": len(document["animations"]) > len(items)}


def _inspect(handle: BinaryIO, file_size: int) -> dict[str, Any]:
    document, binary_offset, binary_length = _read_document(handle, file_size)
    asset = _object(document.get("asset"))
    if asset.get("version") != "2.0" or asset.get("minVersion", "2.0") != "2.0":
        _invalid("Only glTF 2.0 asset metadata is supported")
    for key in _ARRAYS:
        document[key] = [_object(value) for value in _array(document.get(key, []))]
    declared_extensions: set[str] = set()
    for key in ("extensionsUsed", "extensionsRequired"):
        for name in _array(document.get(key, [])):
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,128}", name):
                _invalid("GLB extension declaration has an invalid type or name")
            declared_extensions.add(name)
    _, compressed_views = _validate_storage(document, binary_length, binary_offset is not None)
    _validate_references(document)
    meshes, compression = _mesh_report(document, compressed_views)
    compression |= declared_extensions & _COMPRESSION
    return {"format": "GLB", "glb_version": 2, "file_size_bytes": file_size,
            "meshes": meshes, "materials": _material_report(document),
            "images": _image_report(document, handle, binary_offset, compressed_views),
            "skins": _skin_report(document), "animations": _animation_report(document),
            "compression": {"present": bool(compression), "extensions": sorted(compression),
                            "decode_supported": False},
            "unrecognized_extensions_count": len(declared_extensions - _KNOWN_EXTENSIONS),
            "limitations": list(_LIMITATIONS)}


def inspect_glb(file_path: str) -> dict[str, Any]:
    """Inspect a local regular .glb without authentication, network or file writes.

    Errors use fixed messages: neither input paths nor document-controlled data
    are included in failures returned to MCP clients.
    """
    if not isinstance(file_path, str) or not file_path.strip() or "\x00" in file_path:
        _invalid("file_path must be a non-empty local .glb path")
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", file_path) or file_path.startswith(("//", "\\\\")):
        _invalid("file_path must name a local file, not a URI or network path")
    path = Path(file_path).expanduser()
    if path.suffix.lower() != ".glb":
        _invalid("Only local .glb files are supported")
    descriptor = None
    try:
        # O_NONBLOCK prevents a raced FIFO replacement from blocking on open.
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = None
            before = os.fstat(handle.fileno())
            if not stat.S_ISREG(before.st_mode):
                _invalid("file_path must name a regular local file")
            if before.st_size < 20 or before.st_size > MAX_GLB_BYTES:
                _invalid("GLB file must contain at least 20 bytes and be no larger than 512 MiB")
            report = _inspect(handle, before.st_size)
            handle.seek(0)
            digest = hashlib.sha256()
            remaining = before.st_size
            while remaining:
                block = _read_exact(handle, min(1024 * 1024, remaining))
                digest.update(block)
                remaining -= len(block)
            after = os.fstat(handle.fileno())
            if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                _invalid("GLB file changed during inspection; inspect a stable local file")
            report["sha256"] = digest.hexdigest()
            return report
    except ToolInputError:
        raise
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError, UnicodeError, struct.error):
        raise ToolInputError("Cannot inspect local GLB: unreadable file or malformed metadata") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)
