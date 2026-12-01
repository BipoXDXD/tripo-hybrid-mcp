"""Behavior and adversarial tests for bounded, offline GLB inspection."""

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import zlib

from tripo_studio_mcp import glb_inspection
from tripo_studio_mcp.glb_inspection import inspect_glb
from tripo_studio_mcp.protocol import ToolInputError


def _chunk(kind, data):
    return struct.pack("<II", len(data), kind) + data


def _glb(document, binary=None):
    data = json.dumps(document, separators=(",", ":")).encode()
    data += b" " * (-len(data) % 4)
    chunks = _chunk(0x4E4F534A, data)
    if binary is not None:
        chunks += _chunk(0x004E4942, binary + b"\0" * (-len(binary) % 4))
    return struct.pack("<4sII", b"glTF", 2, len(chunks) + 12) + chunks


def _geometry():
    binary = b"\0" * 36 + struct.pack("<3H", 0, 1, 2) + b"\0\0" + b"\0" * 24
    return {
        "asset": {"version": "2.0"}, "buffers": [{"byteLength": len(binary)}],
        "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": 36},
                        {"buffer": 0, "byteOffset": 36, "byteLength": 6},
                        {"buffer": 0, "byteOffset": 44, "byteLength": 24}],
        "accessors": [{"bufferView": 0, "componentType": 5126, "type": "VEC3", "count": 3},
                      {"bufferView": 1, "componentType": 5123, "type": "SCALAR", "count": 3},
                      {"bufferView": 2, "componentType": 5126, "type": "VEC2", "count": 3}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "TEXCOORD_0": 2}, "indices": 1}]}],
        "nodes": [{"mesh": 0}], "scenes": [{"nodes": [0]}], "scene": 0,
    }, binary


def _png(width, height):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) + chunk(b"IEND", b"")


def _jpeg(width, height, prefix=b""):
    sof = bytes([8]) + struct.pack(">HH", height, width) + bytes([3, 1, 0x11, 0, 2, 0x11, 0, 3, 0x11, 0])
    return b"\xff\xd8" + prefix + b"\xff\xc0" + struct.pack(">H", len(sof) + 2) + sof + b"\xff\xd9"


class GlbInspectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.path = self.directory / "model.glb"

    def inspect(self, document=None, binary=None, raw=None):
        self.path.write_bytes(raw if raw is not None else _glb(document or {"asset": {"version": "2.0"}}, binary))
        return inspect_glb(str(self.path))

    def test_declared_geometry_uv_and_hash_are_read_only(self):
        document, binary = _geometry()
        self.path.write_bytes(_glb(document, binary))
        before = self.path.read_bytes()
        state = set(self.directory.iterdir())
        original_open = os.open
        with patch("tripo_studio_mcp.glb_inspection.os.open", wraps=original_open) as opened, \
             patch("urllib.request.urlopen", side_effect=AssertionError("network forbidden")), \
             patch("socket.socket", side_effect=AssertionError("network forbidden")), \
             patch("subprocess.Popen", side_effect=AssertionError("subprocess forbidden")):
            report = inspect_glb(str(self.path))
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(opened.call_args.args[1] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT), 0)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(set(self.directory.iterdir()), state)
        self.assertEqual(report["sha256"], hashlib.sha256(before).hexdigest())
        self.assertEqual(report["meshes"]["declared_vertex_count"], 3)
        self.assertEqual(report["meshes"]["declared_index_count"], 3)
        self.assertEqual(report["meshes"]["declared_triangle_count"], 1)
        self.assertEqual(report["meshes"]["primitives"][0]["texcoord_sets"], [0])
        self.assertFalse(report["compression"]["present"])

    def test_modes_use_declared_element_counts_without_expanding_instances(self):
        document, binary = _geometry()
        primitive = document["meshes"][0]["primitives"][0]
        document["meshes"][0]["primitives"] = [{**primitive, "mode": mode} for mode in range(7)]
        document["nodes"].append({"mesh": 0})
        report = self.inspect(document, binary)["meshes"]
        self.assertEqual([item["triangle_count"] for item in report["primitives"]], [0, 0, 0, 0, 1, 1, 1])
        self.assertEqual(report["declared_vertex_count"], 21)
        self.assertEqual(report["declared_triangle_count"], 3)

    def test_nonindexed_primitive_uses_vertex_count(self):
        document, binary = _geometry()
        del document["meshes"][0]["primitives"][0]["indices"]
        primitive = self.inspect(document, binary)["meshes"]["primitives"][0]
        self.assertIsNone(primitive["index_count"])
        self.assertEqual(primitive["triangle_count"], 1)

    def test_material_maps_and_png_jpeg_header_dimensions(self):
        document, binary = _geometry()
        png, jpeg = _png(2048, 1024), _jpeg(4096, 2048)
        document["bufferViews"] += [{"buffer": 0, "byteOffset": len(binary), "byteLength": len(png)},
                                    {"buffer": 0, "byteOffset": len(binary) + len(png), "byteLength": len(jpeg)}]
        binary += png + jpeg
        document["buffers"][0]["byteLength"] = len(binary)
        document["images"] = [{"bufferView": 3, "mimeType": "image/png", "name": "SECRET"},
                              {"bufferView": 4, "mimeType": "image/jpeg"}]
        document["textures"] = [{"source": 0}, {"source": 1}]
        document["materials"] = [{"pbrMetallicRoughness": {"baseColorTexture": {"index": 0},
                                                            "metallicRoughnessTexture": {"index": 1}},
                                  "normalTexture": {"index": 1}, "occlusionTexture": {"index": 0},
                                  "emissiveTexture": {"index": 0}}]
        document["meshes"][0]["primitives"][0]["material"] = 0
        report = self.inspect(document, binary)
        self.assertEqual(report["materials"]["map_presence_counts"], dict.fromkeys(
            ("base_color", "metallic_roughness", "normal", "occlusion", "emissive"), 1))
        self.assertEqual([(item["width"], item["height"]) for item in report["images"]["items"]], [(2048, 1024), (4096, 2048)])
        self.assertEqual(report["images"]["unknown_dimensions_count"], 0)
        self.assertNotIn("SECRET", json.dumps(report))

    def test_unknown_and_truncated_image_headers_do_not_claim_dimensions(self):
        for mime, data in (("image/ktx2", b"unknown"), ("image/png", _png(2, 2)[:20]),
                           ("image/jpeg", b"\xff\xd8\xff\xe0\0\x20short")):
            with self.subTest(mime=mime):
                document = {"asset": {"version": "2.0"}, "buffers": [{"byteLength": len(data)}],
                            "bufferViews": [{"buffer": 0, "byteLength": len(data)}],
                            "images": [{"bufferView": 0, "mimeType": mime}]}
                images = self.inspect(document, data)["images"]
                self.assertEqual(images["unknown_dimensions_count"], 1)
                self.assertIsNone(images["items"][0]["width"])
                self.assertEqual(images["dimension_counts"], [])

    def test_embedded_image_data_uri_is_bounded_and_not_echoed(self):
        import base64
        uri = "data:image/png;base64," + base64.b64encode(_png(17, 31)).decode()
        report = self.inspect({"asset": {"version": "2.0"}, "images": [{"uri": uri}]})
        self.assertEqual(report["images"]["dimension_counts"], [{"mime_type": "image/png", "width": 17, "height": 31, "count": 1}])
        self.assertNotIn(uri, json.dumps(report))

    def test_jpeg_progressive_headers_preserve_budget_and_skip_large_app_segments(self):
        jpeg = _jpeg(128, 64) + b"\0" * (64 * 1024)
        images = 20
        document = {"asset": {"version": "2.0"}, "buffers": [{"byteLength": len(jpeg) * images}],
                    "bufferViews": [{"buffer": 0, "byteOffset": len(jpeg) * index, "byteLength": len(jpeg)}
                                    for index in range(images)],
                    "images": [{"bufferView": index, "mimeType": "image/jpeg"} for index in range(images)]}
        with patch.object(glb_inspection, "MAX_IMAGE_HEADER_TOTAL_BYTES", images * 4096):
            report = self.inspect(document, jpeg * images)["images"]
        self.assertEqual(report["unknown_dimensions_count"], 0)
        self.assertEqual(report["dimension_counts"][0]["count"], images)
        app_payload = b"x" * 12000
        jpeg = _jpeg(640, 320, b"\xff\xe1" + struct.pack(">H", len(app_payload) + 2) + app_payload)
        document = {"asset": {"version": "2.0"}, "buffers": [{"byteLength": len(jpeg)}],
                    "bufferViews": [{"buffer": 0, "byteLength": len(jpeg)}],
                    "images": [{"bufferView": 0, "mimeType": "image/jpeg"}]}
        report = self.inspect(document, jpeg)["images"]
        self.assertEqual(report["items"][0]["width"], 640)
        with patch.object(glb_inspection, "MAX_IMAGE_HEADER_BYTES", 4096):
            report = self.inspect(document, jpeg)["images"]
        self.assertEqual(report["unknown_dimensions_count"], 1)
        with patch.object(glb_inspection, "MAX_IMAGE_HEADER_TOTAL_BYTES", 0):
            report = self.inspect(document, jpeg)["images"]
        self.assertEqual(report["unknown_dimensions_count"], 1)

    def test_meshopt_virtual_fallback_and_draco_are_metadata_only(self):
        document, binary = _geometry()
        document["buffers"].append({"byteLength": 36, "extensions": {"EXT_meshopt_compression": {"fallback": True}}})
        document["bufferViews"][0] = {"buffer": 1, "byteLength": 36, "byteStride": 12,
                                      "extensions": {"EXT_meshopt_compression": {
                                          "buffer": 0, "byteOffset": 0, "byteLength": 12,
                                          "byteStride": 12, "count": 3, "mode": "ATTRIBUTES"}}}
        primitive = document["meshes"][0]["primitives"][0]
        primitive["extensions"] = {"KHR_draco_mesh_compression": {"bufferView": 1, "attributes": {"POSITION": 0}}}
        report = self.inspect(document, binary)
        self.assertEqual(report["compression"]["extensions"], ["EXT_meshopt_compression", "KHR_draco_mesh_compression"])
        self.assertTrue(report["meshes"]["primitives"][0]["compressed"])
        self.assertFalse(report["compression"]["decode_supported"])
        self.assertEqual(report["meshes"]["declared_triangle_count"], 1)

    def test_skin_and_animation_counts_and_metadata_duration(self):
        document, binary = _geometry()
        document["skins"] = [{"joints": [0, 1]}]
        document["nodes"] = [{"mesh": 0, "skin": 0}, {}]
        document["accessors"] += [{"componentType": 5126, "type": "SCALAR", "count": 2, "min": [1.0], "max": [3.5]},
                                  {"componentType": 5126, "type": "VEC3", "count": 2}]
        document["animations"] = [{"samplers": [{"input": 3, "output": 4}],
                                   "channels": [{"sampler": 0, "target": {"node": 1, "path": "translation"}}]}]
        report = self.inspect(document, binary)
        self.assertEqual(report["skins"]["joint_reference_count"], 2)
        self.assertEqual(report["skins"]["unique_joint_count"], 2)
        self.assertEqual(report["animations"]["channel_count"], 1)
        self.assertEqual(report["animations"]["items"][0]["duration_seconds"], 2.5)
        del document["accessors"][3]["min"]
        report = self.inspect(document, binary)
        self.assertIsNone(report["animations"]["items"][0]["duration_seconds"])

    def test_external_uris_rejected_without_opening_resources_or_echoing_secrets(self):
        for location in ("buffers", "images"):
            for uri in ("https://example.invalid/private?token=SECRET", "file:///secret.glb", "../secret.bin"):
                with self.subTest(location=location, uri=uri):
                    document = {"asset": {"version": "2.0"}, location: [{"uri": uri, "byteLength": 4}]}
                    self.path.write_bytes(_glb(document, b"\0" * 4))
                    with patch("tripo_studio_mcp.glb_inspection.os.open", wraps=os.open) as opened:
                        with self.assertRaises(ToolInputError) as raised:
                            inspect_glb(str(self.path))
                    self.assertEqual(opened.call_count, 1)
                    self.assertEqual(opened.call_args.args[0], self.path)
                    self.assertNotIn(uri, str(raised.exception))
                    self.assertNotIn("SECRET", str(raised.exception))

    def test_local_path_types_extension_and_nonregular_paths(self):
        for value in (None, 12, "", "https://example.invalid/private.glb?SECRET", "file:///secret.glb", "model.gltf", "bad\0.glb"):
            with self.subTest(value=value), self.assertRaises(ToolInputError):
                inspect_glb(value)
        folder = self.directory / "folder.glb"
        folder.mkdir()
        with self.assertRaises(ToolInputError):
            inspect_glb(str(folder))
        if hasattr(os, "mkfifo"):
            fifo = self.directory / "fifo.glb"
            os.mkfifo(fifo)
            with self.assertRaises(ToolInputError):
                inspect_glb(str(fifo))

    def test_malformed_glb_headers_and_chunks_are_domain_errors(self):
        valid = _glb({"asset": {"version": "2.0"}})
        cases = [b"x" * 20, b"BAD!" + valid[4:], valid[:4] + struct.pack("<I", 1) + valid[8:],
                 valid[:8] + struct.pack("<I", len(valid) + 4) + valid[12:], valid[:-1],
                 valid[:16] + struct.pack("<I", 0x004E4942) + valid[20:],
                 valid[:12] + struct.pack("<I", 5) + valid[16:],
                 valid[:12] + struct.pack("<I", 0xFFFFFFFC) + valid[16:]]
        for raw in cases:
            with self.subTest(raw=raw[:20]), self.assertRaises(ToolInputError):
                self.inspect(raw=raw)
        duplicate = valid[12:] * 2
        with self.assertRaises(ToolInputError):
            self.inspect(raw=struct.pack("<4sII", b"glTF", 2, len(duplicate) + 12) + duplicate)

    def test_unknown_chunk_is_skipped_but_duplicate_or_late_bin_is_rejected(self):
        valid = _glb({"asset": {"version": "2.0"}})
        body = valid[12:] + _chunk(0x12345678, b"test")
        report = self.inspect(raw=struct.pack("<4sII", b"glTF", 2, len(body) + 12) + body)
        self.assertEqual(report["meshes"]["count"], 0)
        body += _chunk(0x004E4942, b"\0" * 4)
        with self.assertRaises(ToolInputError):
            self.inspect(raw=struct.pack("<4sII", b"glTF", 2, len(body) + 12) + body)

    def test_invalid_metadata_types_ranges_and_indices_fail(self):
        mutations = [
            lambda d: d.update(meshes={}),
            lambda d: d["buffers"][0].update(byteLength=2),
            lambda d: d["bufferViews"][0].update(buffer=99),
            lambda d: d["bufferViews"][0].update(byteLength=99_999),
            lambda d: d["accessors"][0].update(count=True),
            lambda d: d["accessors"][0].update(count=4),
            lambda d: d["accessors"][0].update(bufferView=-1),
            lambda d: d["accessors"][0].update(type=[]),
            lambda d: d["accessors"][0].update(byteOffset=1),
            lambda d: d["accessors"][0].update(min=[1, 2]),
            lambda d: d["accessors"][0].update(min=[2, 2, 2], max=[1, 1, 1]),
            lambda d: d["meshes"][0]["primitives"][0].update(indices=99),
            lambda d: d["meshes"][0]["primitives"][0].update(mode=7),
            lambda d: d["meshes"][0]["primitives"][0].update(material=0),
            lambda d: d["nodes"][0].update(mesh=99),
            lambda d: d["scenes"][0].update(nodes=[True]),
            lambda d: d.update(scene=3),
            lambda d: d.update(skins=[{"joints": [3]}]),
            lambda d: d.update(textures=[{"source": 99}]),
            lambda d: d.update(materials=[{"normalTexture": {"index": 99}}]),
        ]
        document, binary = _geometry()
        for mutation in mutations:
            changed = deepcopy(document)
            mutation(changed)
            with self.subTest(document=changed), self.assertRaises(ToolInputError):
                self.inspect(changed, binary)

    def test_sparse_accessor_ranges_are_checked_without_decoding(self):
        document, binary = _geometry()
        document["accessors"][0]["sparse"] = {"count": 1, "indices": {"bufferView": 1, "componentType": 5123},
                                               "values": {"bufferView": 0}}
        self.inspect(document, binary)
        document["accessors"][0]["sparse"]["indices"]["byteOffset"] = 6
        with self.assertRaises(ToolInputError):
            self.inspect(document, binary)

    def test_json_budget_depth_duplicate_keys_and_nonfinite_values(self):
        for raw_json in (b'{"asset":{"version":"2.0"},"asset":{}}',
                         b'{"asset":{"version":"2.0"},"extras":NaN}', b'{"asset":\xff}'):
            raw_json += b" " * (-len(raw_json) % 4)
            body = _chunk(0x4E4F534A, raw_json)
            with self.subTest(raw_json=raw_json), self.assertRaises(ToolInputError):
                self.inspect(raw=struct.pack("<4sII", b"glTF", 2, len(body) + 12) + body)
        with patch.object(glb_inspection, "MAX_JSON_TOKENS", 20):
            with self.assertRaisesRegex(ToolInputError, "structural"):
                self.inspect({"asset": {"version": "2.0"}, "extras": list(range(100))})
        with patch.object(glb_inspection, "MAX_JSON_DEPTH", 3):
            with self.assertRaisesRegex(ToolInputError, "nesting"):
                self.inspect({"asset": {"version": "2.0"}, "extras": [[[[0]]]]})
        with patch.object(glb_inspection, "MAX_JSON_BYTES", 8):
            with self.assertRaises(ToolInputError):
                self.inspect()
        with patch.object(glb_inspection, "MAX_GLB_BYTES", 20):
            with self.assertRaises(ToolInputError):
                self.inspect()

    def test_report_arrays_are_capped_and_aggregate_counts_remain_exact(self):
        document, binary = _geometry()
        primitive = document["meshes"][0]["primitives"][0]
        document["meshes"][0]["primitives"] = [primitive] * 205
        meshes = self.inspect(document, binary)["meshes"]
        self.assertEqual(meshes["primitive_count"], 205)
        self.assertEqual(meshes["declared_triangle_count"], 205)
        self.assertEqual(len(meshes["primitives"]), 200)
        self.assertTrue(meshes["primitives_truncated"])

    def test_changed_file_during_inspection_is_rejected(self):
        document, binary = _geometry()
        self.path.write_bytes(_glb(document, binary))
        original = glb_inspection._inspect
        def modify(handle, size):
            result = original(handle, size)
            with self.path.open("ab") as changed:
                changed.write(b"X")
            return result
        with patch.object(glb_inspection, "_inspect", side_effect=modify), self.assertRaisesRegex(ToolInputError, "changed"):
            inspect_glb(str(self.path))


if __name__ == "__main__":
    unittest.main()
