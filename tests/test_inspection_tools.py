"""Local GLB inspection contracts, real fixture comparisons and offline MCP calls."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import zlib

from tripo_studio_mcp.app import build_application
from tripo_studio_mcp.config import AppConfig
from tripo_studio_mcp.inspection_tools import build_inspection_tool, validate_inspection_arguments
from tripo_studio_mcp.protocol import McpServer, ToolInputError, ToolRegistry


def _png(width: int, height: int) -> bytes:
    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    scanlines = (b"\0" + bytes((32, 64, 96, 255)) * width) * height
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(scanlines))
        + chunk(b"IEND", b"")
    )


def _write_glb(
    path: Path, *, triangles=1, pbr=False, dimensions=((2, 2),), joints=0, animated=False
) -> Path:
    """Create a GLB with actual geometry bytes and valid embedded PNG images."""
    binary = bytearray()
    document = {
        "asset": {"version": "2.0"}, "buffers": [], "bufferViews": [], "accessors": [],
        "meshes": [], "nodes": [{"mesh": 0}], "scenes": [{"nodes": [0]}], "scene": 0,
        "materials": [], "images": [], "textures": [],
    }

    def view(data):
        binary.extend(b"\0" * (-len(binary) % 4))
        index = len(document["bufferViews"])
        document["bufferViews"].append({"buffer": 0, "byteOffset": len(binary), "byteLength": len(data)})
        binary.extend(data)
        return index

    vertex_count = triangles * 3
    positions = [0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0] * triangles
    position_view = view(struct.pack("<" + "f" * len(positions), *positions))
    index_view = view(struct.pack("<" + "H" * vertex_count, *range(vertex_count)))
    texcoords = [0.0, 0.0, 1.0, 0.0, 0.0, 1.0] * triangles
    uv_view = view(struct.pack("<" + "f" * len(texcoords), *texcoords))
    document["accessors"] = [
        {"bufferView": position_view, "componentType": 5126, "count": vertex_count, "type": "VEC3",
         "min": [0, 0, 0], "max": [1, 1, 0]},
        {"bufferView": index_view, "componentType": 5123, "count": vertex_count, "type": "SCALAR"},
        {"bufferView": uv_view, "componentType": 5126, "count": vertex_count, "type": "VEC2"},
    ]
    primitive = {"attributes": {"POSITION": 0, "TEXCOORD_0": 2}, "indices": 1, "mode": 4}
    document["meshes"] = [{"primitives": [primitive]}]
    for width, height in dimensions:
        image_index = len(document["images"])
        document["images"].append({"bufferView": view(_png(width, height)), "mimeType": "image/png"})
        document["textures"].append({"source": image_index})
    if dimensions:
        metallic_roughness = {"baseColorTexture": {"index": 0}}
        material = {"pbrMetallicRoughness": metallic_roughness}
        if pbr:
            metallic_roughness["metallicRoughnessTexture"] = {"index": 0}
            material["normalTexture"] = {"index": 0}
            material["occlusionTexture"] = {"index": 0}
            material["emissiveTexture"] = {"index": 0}
        document["materials"] = [material]
        primitive["material"] = 0
    if joints:
        document["nodes"].extend({} for _ in range(joints))
        document["scenes"][0]["nodes"].extend(range(1, joints + 1))
        document["skins"] = [{"joints": list(range(1, joints + 1))}]
    if animated:
        input_index = len(document["accessors"])
        document["accessors"].extend([
            {"bufferView": view(struct.pack("<ff", 0, 1)), "componentType": 5126, "count": 2,
             "type": "SCALAR", "min": [0], "max": [1]},
            {"bufferView": view(struct.pack("<ffffff", 0, 0, 0, 1, 1, 1)), "componentType": 5126,
             "count": 2, "type": "VEC3"},
        ])
        document["animations"] = [{
            "samplers": [{"input": input_index, "output": input_index + 1}],
            "channels": [{"sampler": 0, "target": {"node": 0, "path": "translation"}}],
        }]
    document["buffers"] = [{"byteLength": len(binary)}]
    raw_json = json.dumps(document, separators=(",", ":")).encode()
    raw_json += b" " * (-len(raw_json) % 4)
    binary.extend(b"\0" * (-len(binary) % 4))
    chunks = struct.pack("<I4s", len(raw_json), b"JSON") + raw_json
    chunks += struct.pack("<I4s", len(binary), b"BIN\0") + binary
    path.write_bytes(struct.pack("<4sII", b"glTF", 2, 12 + len(chunks)) + chunks)
    return path


@contextmanager
def _read_only_offline():
    """Fail at attempted network, credential access, subprocess or local mutation."""
    original_open = io.open
    original_os_open = os.open

    def read_open(file, mode="r", *args, **kwargs):
        if any(flag in mode for flag in "wax+"):
            raise AssertionError("Local mutation forbidden")
        return original_open(file, mode, *args, **kwargs)

    def read_os_open(file, flags, *args, **kwargs):
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            raise AssertionError("Local mutation forbidden")
        return original_os_open(file, flags, *args, **kwargs)

    with ExitStack() as stack:
        for target in (
            "socket.getaddrinfo", "socket.create_connection", "socket.socket.connect",
            "urllib.request.urlopen", "urllib.request.OpenerDirector.open", "subprocess.run",
            "tripo_studio_mcp.config.AppConfig.resolve_api_key",
            "tripo_studio_mcp.studio_auth.credential_store",
            "tripo_studio_mcp.studio_auth.FileCredentialStore.load",
            "tripo_studio_mcp.studio_auth.MacKeychainCredentialStore.load",
            "os.mkdir", "os.unlink", "os.replace", "os.rename",
        ):
            stack.enter_context(patch(target, side_effect=AssertionError("Offline read-only operation violated")))
        stack.enter_context(patch("io.open", side_effect=read_open))
        stack.enter_context(patch("builtins.open", side_effect=read_open))
        stack.enter_context(patch("os.open", side_effect=read_os_open))
        yield


class TestInspectionTools(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).parents[1] / "work" / "inspect-tool"
        scratch.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.tool = build_inspection_tool()
        self.baseline = _write_glb(self.root / "baseline.glb", triangles=2, pbr=True, joints=2, animated=True)
        self.current = _write_glb(self.root / "current.glb", dimensions=((4, 4),))

    def test_schema_and_annotations_expose_only_local_read_arguments(self):
        wire = self.tool.to_wire()
        self.assertEqual(wire["name"], "tripo_inspect_model")
        self.assertEqual(wire["inputSchema"]["required"], ["file_path"])
        self.assertEqual(set(wire["inputSchema"]["properties"]), {"file_path", "compare_to_file_path"})
        self.assertFalse(wire["inputSchema"]["additionalProperties"])
        self.assertEqual(wire["annotations"], {
            "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False,
        })
        self.assertIn("FREE", wire["description"])

    def test_syntax_validation_does_not_touch_files_even_when_they_do_not_exist(self):
        arguments = {"file_path": str(self.root / "not-created.glb"),
                     "compare_to_file_path": str(self.root / "also-not-created.GLB")}
        with patch.object(Path, "stat", side_effect=AssertionError("stat forbidden")), \
                patch.object(Path, "resolve", side_effect=AssertionError("resolve forbidden")), \
                patch.object(Path, "open", side_effect=AssertionError("read forbidden")):
            result = validate_inspection_arguments(arguments)
        self.assertEqual(result, arguments)
        self.assertIsNot(result, arguments)

    def test_invalid_arguments_are_rejected_before_inspecting_either_file(self):
        invalid = [
            {}, {"file_path": None}, {"file_path": True}, {"file_path": []}, {"file_path": ""},
            {"file_path": "relative.glb"}, {"file_path": "~/file.glb"},
            {"file_path": "https://example.test/model.glb"}, {"file_path": "file:///model.glb"},
            {"file_path": "//server/share/model.glb"}, {"file_path": "/model.gltf"},
            {"file_path": "/model.glb\0"}, {"file_path": "/model.glb\n"}, {"file_path": " /model.glb"},
            {"file_path": str(self.current), "compare_to_file_path": None},
            {"file_path": str(self.current), "compare_to_file_path": "relative.glb"},
            *({"file_path": str(self.current), key: True} for key in ("approved_spend", "approved_write", "dry_run", "max_credits")),
        ]
        with patch("tripo_studio_mcp.inspection_tools.inspect_glb", side_effect=AssertionError("parser must not run")):
            for arguments in invalid:
                with self.subTest(arguments=arguments), self.assertRaises(ToolInputError):
                    self.tool.handler(arguments)

    def test_inspection_is_offline_zero_credit_idempotent_and_preserves_files(self):
        before = {path.name: path.read_bytes() for path in self.root.iterdir()}
        with _read_only_offline():
            first = self.tool.handler({"file_path": str(self.current)})
            second = self.tool.handler({"file_path": str(self.current)})
        self.assertEqual(first, second)
        self.assertEqual((first["origin"], first["billing_source"], first["credits_consumed"]), ("local", "none", 0))
        self.assertEqual(first["inspection"]["sha256"], hashlib.sha256(before[self.current.name]).hexdigest())
        self.assertEqual(first["inspection"]["meshes"]["declared_triangle_count"], 1)
        self.assertEqual(first["inspection"]["meshes"]["primitives"][0]["texcoord_sets"], [0])
        self.assertNotIn("comparison", first)
        self.assertEqual(before, {path.name: path.read_bytes() for path in self.root.iterdir()})

    def test_comparison_warns_on_pbr_loss_without_claiming_larger_images_are_better(self):
        with _read_only_offline():
            result = self.tool.handler({"file_path": str(self.current), "compare_to_file_path": str(self.baseline)})
        comparison = result["comparison"]
        self.assertEqual(comparison["direction"], "current_minus_baseline")
        self.assertEqual(comparison["geometry"]["declared_triangle_count"], {"baseline": 2, "current": 1, "delta": -1})
        self.assertEqual(comparison["pbr_maps"]["counts"]["base_color"]["delta"], 0)
        self.assertEqual(set(comparison["pbr_maps"]["lost_map_types"]), {"metallic_roughness", "normal", "occlusion", "emissive"})
        self.assertEqual(comparison["pbr_maps"]["counts"]["metallic_roughness"], {"baseline": 1, "current": 0, "delta": -1})
        self.assertTrue(comparison["warnings"])
        resolutions = comparison["image_resolutions"]
        self.assertTrue(resolutions["changed"])
        self.assertEqual(resolutions["baseline"]["dimensions"][0]["width"], 2)
        self.assertEqual(resolutions["current"]["dimensions"][0]["width"], 4)
        self.assertEqual(comparison["rigging"]["unique_joint_count"]["delta"], -2)
        self.assertEqual(comparison["animations"]["count"]["delta"], -1)
        self.assertEqual(comparison["animations"]["channel_count"]["delta"], -1)
        self.assertIn("without matching materials", " ".join(comparison["limitations"]))
        self.assertIn("larger dimensions do not establish better visual quality", " ".join(comparison["limitations"]))
        self.assertNotIn("quality_score", comparison)

    def test_identical_file_comparison_reports_zero_deltas_and_no_map_loss(self):
        with _read_only_offline():
            result = self.tool.handler({"file_path": str(self.baseline), "compare_to_file_path": str(self.baseline)})
        comparison = result["comparison"]
        self.assertEqual(comparison["geometry"]["declared_triangle_count"]["delta"], 0)
        self.assertEqual(comparison["pbr_maps"]["lost_map_types"], [])
        self.assertEqual(comparison["warnings"], [])
        self.assertFalse(comparison["image_resolutions"]["changed"])

    def test_truncated_resolution_histogram_does_not_claim_an_exact_comparison(self):
        many = _write_glb(self.root / "many.glb", dimensions=tuple((1, size) for size in range(1, 205)))
        with _read_only_offline():
            result = self.tool.handler({"file_path": str(many), "compare_to_file_path": str(many)})
        comparison = result["comparison"]
        self.assertEqual(result["inspection"]["images"]["count"], 204)
        self.assertTrue(comparison["image_resolutions"]["current"]["dimensions_truncated"])
        self.assertIsNone(comparison["image_resolutions"]["changed"])
        self.assertTrue(any("truncated" in warning for warning in comparison["warnings"]))

    def test_mcp_returns_tool_errors_and_keeps_processing_after_invalid_glb(self):
        registry = ToolRegistry()
        registry.register(self.tool)
        server = McpServer(registry)
        invalid = self.root / "invalid.glb"
        invalid.write_bytes(b"not a GLB")
        with _read_only_offline():
            failure = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": self.tool.name, "arguments": {"file_path": str(invalid)},
            }})
            success = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": self.tool.name, "arguments": {"file_path": str(self.current)},
            }})
        self.assertTrue(failure["result"]["isError"])
        self.assertFalse(success["result"]["isError"])
        self.assertEqual(json.loads(success["result"]["content"][0]["text"])["credits_consumed"], 0)

    def test_application_registers_local_tool_in_api_only_mode_and_dispatches_mcp(self):
        config = AppConfig(state_dir=self.root / "state", output_dir=self.root / "outputs")
        with _read_only_offline():
            app = build_application(config, studio_enabled=False)
            self.assertIsNotNone(app.registry.get("tripo_inspect_model"))
            response = app.server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                "name": "tripo_inspect_model", "arguments": {
                    "file_path": str(self.current), "compare_to_file_path": str(self.baseline),
                },
            }})
        self.assertFalse(response["result"]["isError"])
        result = json.loads(response["result"]["content"][0]["text"])
        self.assertEqual(result["origin"], "local")
        self.assertIn("metallic_roughness", result["comparison"]["pbr_maps"]["lost_map_types"])


if __name__ == "__main__":
    unittest.main()
