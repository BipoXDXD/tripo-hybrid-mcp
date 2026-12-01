"""Offline unit tests for Tripo V3 validators and credit pricing guards."""

from __future__ import annotations

import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tripo_studio_mcp.pricing import enforce_spending_guard, estimate_operation_credits
from tripo_studio_mcp.protocol import ToolError, ToolInputError
from tripo_studio_mcp.validators import (
    DEFAULT_3D_MODEL,
    build_convert_payload,
    build_decimate_payload,
    build_edit_multiview_payload,
    build_generate_image_payload,
    build_image_to_model_payload,
    build_image_to_splat_payload,
    build_mesh_complete_payload,
    build_multiview_to_model_payload,
    build_retarget_payload,
    build_rig_payload,
    build_segment_payload,
    build_smart_segment_payload,
    build_text_to_model_payload,
    build_texture_payload,
    normalize_3d_model_version,
    validate_task_list_ids,
)

_PUBLIC_DNS = [(2, 1, 6, "", ("93.184.216.34", 443))]


class TestModelAliasesAnd3DConstraints(unittest.TestCase):
    def test_3d_model_aliases_and_default(self) -> None:
        self.assertEqual(normalize_3d_model_version(None), DEFAULT_3D_MODEL)
        self.assertEqual(DEFAULT_3D_MODEL, "v3.1-20260211")
        cases = {
            "tripo-p2": "P2-20260801",
            "p2": "P2-20260801",
            "p2.0": "P2-20260801",
            "tripo-v3.1": "v3.1-20260211",
            "v3.1": "v3.1-20260211",
            "h3.1": "v3.1-20260211",
            "tripo-p1": "P1-20260311",
            "p1": "P1-20260311",
            "p1.0": "P1-20260311",
            "v3.0": "v3.0-20250812",
        }
        for alias, wire in cases.items():
            self.assertEqual(normalize_3d_model_version(alias), wire)

        with self.assertRaises(ToolInputError):
            normalize_3d_model_version("v99-unknown")

    def test_p1_constraints(self) -> None:
        ok = build_text_to_model_payload({"prompt": "knight", "model_version": "p1", "face_limit": 5000})
        self.assertEqual(ok["model_version"], "P1-20260311")
        for bad_faces in (49, 20001):
            with self.assertRaises(ToolInputError):
                build_text_to_model_payload({"prompt": "knight", "model_version": "p1", "face_limit": bad_faces})
        for forbidden in (
            {"quad": True},
            {"smart_low_poly": True},
            {"generate_parts": True},
            {"geometry_quality": "detailed"},
        ):
            with self.assertRaises(ToolInputError):
                build_text_to_model_payload({"prompt": "knight", "model_version": "p1", **forbidden})

    def test_p2_constraints(self) -> None:
        ok_tri = build_text_to_model_payload({"prompt": "dragon", "model_version": "p2", "face_limit": 50000})
        self.assertEqual(ok_tri["model_version"], "P2-20260801")
        ok_quad = build_text_to_model_payload(
            {"prompt": "dragon", "model_version": "tripo-p2", "quad": True, "face_limit": 25000}
        )
        self.assertTrue(ok_quad["quad"])

        with self.assertRaises(ToolInputError):
            build_text_to_model_payload({"prompt": "dragon", "model_version": "p2", "face_limit": 47})
        with self.assertRaises(ToolInputError):
            build_text_to_model_payload({"prompt": "dragon", "model_version": "p2", "face_limit": 50001})
        with self.assertRaises(ToolInputError):
            build_text_to_model_payload({"prompt": "dragon", "model_version": "p2", "quad": True, "face_limit": 25001})
        for forbidden in ({"smart_low_poly": True}, {"generate_parts": True}, {"geometry_quality": "detailed"}):
            with self.assertRaises(ToolInputError):
                build_text_to_model_payload({"prompt": "dragon", "model_version": "p2", **forbidden})

    def test_v3_smart_low_poly_and_generate_parts_constraints(self) -> None:
        ok_tri = build_text_to_model_payload(
            {"prompt": "chair", "model_version": "v3.1", "smart_low_poly": True, "face_limit": 20000}
        )
        self.assertEqual(ok_tri["face_limit"], 20000)
        ok_quad = build_text_to_model_payload(
            {"prompt": "chair", "model_version": "v3.0", "smart_low_poly": True, "quad": True, "face_limit": 10000}
        )
        self.assertEqual(ok_quad["face_limit"], 10000)

        # Mutually exclusive
        with self.assertRaises(ToolInputError):
            build_text_to_model_payload(
                {"prompt": "chair", "model_version": "v3.1", "smart_low_poly": True, "generate_parts": True}
            )
        # Bounds
        with self.assertRaises(ToolInputError):
            build_text_to_model_payload(
                {"prompt": "chair", "model_version": "v3.1", "smart_low_poly": True, "face_limit": 499}
            )
        with self.assertRaises(ToolInputError):
            build_text_to_model_payload(
                {"prompt": "chair", "model_version": "v3.1", "smart_low_poly": True, "face_limit": 20001}
            )
        with self.assertRaises(ToolInputError):
            build_text_to_model_payload(
                {"prompt": "chair", "model_version": "v3.1", "smart_low_poly": True, "quad": True, "face_limit": 10001}
            )

    def test_v25_is_retired_for_all_texture_qualities(self) -> None:
        for quality in ("fast", "standard", "detailed", "extreme"):
            with self.assertRaisesRegex(ToolInputError, "retired.*2026-12-01"):
                build_text_to_model_payload({"prompt": "lamp", "model_version": "v2.5", "texture_quality": quality})

    def test_multiview_to_model_validation(self) -> None:
        by_task = build_multiview_to_model_payload({"inputs": [{"task_id": "mv-123"}]})
        self.assertEqual(by_task["inputs"], [{"task_id": "mv-123"}])

        by_views = build_multiview_to_model_payload(
            {"inputs": [{"file_token": "tok-f"}, {}, {"file_token": "tok-b"}]}
        )
        self.assertEqual(len(by_views["inputs"]), 3)

        by_named = build_multiview_to_model_payload(
            {"front": {"file_token": "tok-f"}, "right": {"file_token": "tok-r"}}
        )
        self.assertEqual(
            by_named["inputs"],
            [{"file_token": "tok-f"}, {}, {}, {"file_token": "tok-r"}],
        )

        # Missing front
        with self.assertRaises(ToolInputError):
            build_multiview_to_model_payload({"inputs": [{}, {"file_token": "tok-l"}, {"file_token": "tok-b"}]})
        # Only 1 view
        with self.assertRaises(ToolInputError):
            build_multiview_to_model_payload({"inputs": [{"file_token": "tok-f"}, {}]})

    def test_image_to_splat_and_image_to_model(self) -> None:
        splat = build_image_to_splat_payload({"input": {"file_token": "tok-1"}, "model_seed": 42})
        self.assertEqual(splat, {"input": {"file_token": "tok-1"}, "model_seed": 42})

        with patch("socket.getaddrinfo", return_value=_PUBLIC_DNS):
            img3d = build_image_to_model_payload({"input": {"url": "https://example.com/a.png"}})
        self.assertEqual(img3d["input"], {"url": "https://example.com/a.png"})


class Test2DAndPostProcessValidators(unittest.TestCase):
    def test_text_to_image_and_image_to_image(self) -> None:
        ep, mode, payload = build_generate_image_payload({"prompt": "ceramic vase"})
        self.assertEqual(ep, "/v3/generation/text-to-image")
        self.assertEqual(mode, "text_to_image")
        self.assertEqual(payload["model"], "seedream_v4")

        # Aliases
        _, _, banana = build_generate_image_payload({"prompt": "vase", "model": "gemini-2.5-flash"})
        self.assertEqual(banana["model"], "banana")
        _, _, banana_pro = build_generate_image_payload({"prompt": "vase", "model": "gemini-3-pro"})
        self.assertEqual(banana_pro["model"], "banana_pro")
        _, _, banana2 = build_generate_image_payload({"prompt": "vase", "model": "gemini-3.1-flash"})
        self.assertEqual(banana2["model"], "banana2")

        # Transparent background requires png
        with self.assertRaises(ToolInputError):
            build_generate_image_payload({"prompt": "vase", "background": "transparent"})
        with self.assertRaises(ToolInputError):
            build_generate_image_payload({"prompt": "vase", "background": "transparent", "output_format": "webp"})
        _, _, ok_trans = build_generate_image_payload(
            {"prompt": "vase", "background": "transparent", "output_format": "png"}
        )
        self.assertEqual(ok_trans["background"], "transparent")

        # Image-to-image defaults to seedream_v5 and rejects seedream_v4
        ep2, mode2, i2i = build_generate_image_payload({"prompt": "recolor red", "input": {"file_token": "t1"}})
        self.assertEqual(ep2, "/v3/generation/image-to-image")
        self.assertEqual(mode2, "image_to_image")
        self.assertEqual(i2i["model"], "seedream_v5")

        with self.assertRaises(ToolInputError):
            build_generate_image_payload(
                {"prompt": "recolor", "model": "seedream_v4", "input": {"file_token": "t1"}}
            )

        # Max inputs per family: 4 seedream, 10 banana, 16 chat_image
        with self.assertRaises(ToolInputError):
            build_generate_image_payload(
                {"prompt": "merge", "model": "seedream_v5", "inputs": [{"file_token": f"t{i}"} for i in range(5)]}
            )
        _, _, ok_banana10 = build_generate_image_payload(
            {"prompt": "merge", "model": "banana", "inputs": [{"file_token": f"t{i}"} for i in range(10)]}
        )
        self.assertEqual(len(ok_banana10["inputs"]), 10)
        with self.assertRaises(ToolInputError):
            build_generate_image_payload(
                {"prompt": "merge", "model": "banana", "inputs": [{"file_token": f"t{i}"} for i in range(11)]}
            )
        _, _, ok_chat16 = build_generate_image_payload(
            {"prompt": "merge", "model": "chat_image_2", "inputs": [{"file_token": f"t{i}"} for i in range(16)]}
        )
        self.assertEqual(len(ok_chat16["inputs"]), 16)
        with self.assertRaises(ToolInputError):
            build_generate_image_payload(
                {"prompt": "merge", "model": "chat_image_2", "inputs": [{"file_token": f"t{i}"} for i in range(17)]}
            )

    def test_edit_multiview(self) -> None:
        ok = build_edit_multiview_payload(
            {
                "input": {"task_id": "mv-1"},
                "prompts": [{"view": "front", "prompt": "add visor"}, {"view": "back", "prompt": "add cape"}],
            }
        )
        self.assertEqual(len(ok["prompts"]), 2)
        with self.assertRaises(ToolInputError):
            build_edit_multiview_payload(
                {"input": {"task_id": "mv-1"}, "prompts": [{"view": "top", "prompt": "invalid"}]}
            )
        with self.assertRaises(ToolInputError):
            build_edit_multiview_payload(
                {
                    "input": {"task_id": "mv-1"},
                    "prompts": [{"view": "front", "prompt": "a"}, {"view": "front", "prompt": "b"}],
                }
            )

    def test_post_processing_validators(self) -> None:
        tex = build_texture_payload({"input": {"task_id": "t1"}, "model_version": "v3.5"})
        self.assertEqual(tex["model_version"], "v3.5-20260815")
        with self.assertRaises(ToolInputError):
            build_texture_payload({"input": {"task_id": "t1"}, "model_version": "v2.5", "texture_quality": "fast"})

        conv = build_convert_payload(
            {"input": {"task_id": "t1"}, "format": "fbx", "fbx_preset": "blender", "flatten_bottom": True}
        )
        self.assertEqual(conv["format"], "FBX")
        self.assertEqual(conv["fbx_preset"], "blender")
        with self.assertRaises(ToolInputError):
            build_convert_payload({"input": {"task_id": "t1"}, "format": "BLEND"})

        # Decimate v1/v2/v3 rules
        dec3 = build_decimate_payload({"input": {"task_id": "t1"}, "smart_uv": True})
        self.assertEqual(dec3["model_version"], "v3.0")
        with self.assertRaises(ToolInputError):
            build_decimate_payload({"input": {"task_id": "t1"}, "model_version": "v2.0", "smart_uv": True})
        with self.assertRaises(ToolInputError):
            build_decimate_payload({"input": {"task_id": "t1"}, "model_version": "v1.0"})
        with self.assertRaises(ToolInputError):
            build_decimate_payload(
                {"input": {"task_id": "t1"}, "model_version": "v1.0", "face_limit": 5000, "bake": True}
            )
        with self.assertRaises(ToolInputError):
            build_decimate_payload(
                {"input": {"task_id": "t1"}, "model_version": "v1.0", "face_limit": 5000, "part_names": ["head"]}
            )
        dec1 = build_decimate_payload({"input": {"task_id": "t1"}, "model_version": "v1.0", "face_limit": 5000})
        self.assertEqual(dec1["face_limit"], 5000)

        # Segment & mesh complete
        with self.assertRaisesRegex(ToolInputError, "retired"):
            build_segment_payload({"input": {"task_id": "t1"}, "model_version": "v1.0"})
        seg = build_segment_payload({"input": {"task_id": "t1"}, "model_version": "v2.0"})
        self.assertEqual(seg["model_version"], "v2.0-20260430")
        comp = build_mesh_complete_payload(
            {"input": {"task_id": "seg-1"}, "completion_mode": "quick_cap", "part_names": ["arm"]}
        )
        self.assertEqual(comp["completion_mode"], "quick_cap")
        with self.assertRaises(ToolInputError):
            build_mesh_complete_payload({"input": {"file_token": "tok"}})

        # Smart segment accepts successful owned tasks, requires a model transform.
        ss_task = build_smart_segment_payload({"input": {"task_id": "t1"}, "seg_type": "image"})
        self.assertEqual(ss_task["input"], {"task_id": "t1"})
        with self.assertRaises(ToolInputError):
            build_smart_segment_payload({"input": {"file_token": "tok"}, "seg_type": "model"})
        with self.assertRaises(ToolInputError):
            build_smart_segment_payload(
                {"input": {"file_token": "tok"}, "seg_type": "model", "transform": [1.0] * 15}
            )
        with self.assertRaises(ToolInputError):
            build_smart_segment_payload(
                {"input": {"file_token": "tok"}, "seg_type": "model", "transform": [math.nan] + [0.0] * 15}
            )
        ok_ss = build_smart_segment_payload(
            {
                "input": {"file_token": "tok"},
                "seg_type": "model",
                "granularity": "fine",
                "transform": [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1],
            }
        )
        self.assertEqual(len(ok_ss["transform"]), 16)

    def test_rig_retarget_and_task_list(self) -> None:
        rig = build_rig_payload({"input": {"task_id": "m1"}, "model_version": "v2.5", "spec": "mixamo", "out_format": "fbx"})
        self.assertEqual(rig["model_version"], "v2.5-20260210")

        ret1 = build_retarget_payload({"input": {"task_id": "rig-1"}, "animation": "preset:walk"})
        self.assertEqual(ret1["animation"], "preset:walk")
        ret5 = build_retarget_payload({"input": {"task_id": "rig-1"}, "animations": [f"a{i}" for i in range(5)]})
        self.assertEqual(len(ret5["animations"]), 5)

        with self.assertRaises(ToolInputError):
            build_retarget_payload({"input": {"task_id": "rig-1"}, "animation": "a", "animations": ["b"]})
        with self.assertRaises(ToolInputError):
            build_retarget_payload({"input": {"task_id": "rig-1"}, "animations": [f"a{i}" for i in range(6)]})
        with self.assertRaises(ToolInputError):
            build_retarget_payload({"input": {"file_token": "tok"}, "animation": "a"})

        self.assertEqual(len(validate_task_list_ids([f"id-{i}" for i in range(100)])), 100)
        with self.assertRaises(ToolInputError):
            validate_task_list_ids([f"id-{i}" for i in range(101)])

    def test_local_file_path_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "missing.png"
            with self.assertRaises(ToolInputError):
                build_image_to_model_payload({"input": {"file_path": str(bad)}})
            empty = Path(tmp) / "empty.png"
            empty.write_bytes(b"")
            with self.assertRaises(ToolInputError):
                build_image_to_model_payload({"input": {"file_path": str(empty)}})
            wrong_ext = Path(tmp) / "notes.txt"
            wrong_ext.write_text("hello", encoding="utf-8")
            with self.assertRaises(ToolInputError):
                build_image_to_model_payload({"input": {"file_path": str(wrong_ext)}})


class TestPricingAndSpendingGuards(unittest.TestCase):
    def test_v31_known_pricing_and_addons(self) -> None:
        self.assertEqual(
            estimate_operation_credits("text_to_model", {"model_version": "v3.1-20260211", "texture": False})[
                "estimated_credits"
            ],
            10,
        )
        self.assertEqual(
            estimate_operation_credits("text_to_model", {"model_version": "v3.1-20260211", "texture_quality": "fast"})[
                "estimated_credits"
            ],
            20,
        )
        self.assertEqual(
            estimate_operation_credits(
                "text_to_model", {"model_version": "v3.1-20260211", "texture_quality": "detailed"}
            )["estimated_credits"],
            30,
        )
        self.assertEqual(
            estimate_operation_credits(
                "text_to_model", {"model_version": "v3.1-20260211", "texture_quality": "extreme"}
            )["estimated_credits"],
            40,
        )

        # image_to_model + all compatible addons: detailed(40) + geom_detailed(20) + quad(5) + smart_low_poly(10) = 75
        est = estimate_operation_credits(
            "image_to_model",
            {
                "model_version": "v3.1-20260211",
                "texture_quality": "detailed",
                "geometry_quality": "detailed",
                "quad": True,
                "smart_low_poly": True,
            },
        )
        self.assertEqual(est["pricing_mode"], "known_table")
        self.assertEqual(est["estimated_credits"], 75)

        # multiview_to_model extreme(50) + generate_parts(20) = 70
        est_mv = estimate_operation_credits(
            "multiview_to_model",
            {"model_version": "v3.1-20260211", "texture_quality": "extreme", "generate_parts": True},
        )
        self.assertEqual(est_mv["estimated_credits"], 70)

    def test_p2_and_variable_pricing(self) -> None:
        for op in ("text_to_model", "image_to_model", "multiview_to_model"):
            self.assertEqual(
                estimate_operation_credits(op, {"model_version": "P2-20260801", "texture": False})["estimated_credits"],
                100,
            )
            self.assertEqual(
                estimate_operation_credits(op, {"model_version": "P2-20260801", "texture_quality": "standard"})[
                    "estimated_credits"
                ],
                110,
            )
            self.assertEqual(
                estimate_operation_credits(op, {"model_version": "P2-20260801", "texture_quality": "detailed"})[
                    "estimated_credits"
                ],
                120,
            )
            self.assertEqual(
                estimate_operation_credits(op, {"model_version": "P2-20260801", "texture_quality": "extreme"})[
                    "estimated_credits"
                ],
                130,
            )

        var = estimate_operation_credits("unknown_operation", {})
        self.assertIsNone(var["estimated_credits"])
        self.assertEqual(var["pricing_mode"], "variable_server_billed")

    def test_spending_guard_enforcement(self) -> None:
        known = estimate_operation_credits("text_to_model", {"model_version": "v3.1-20260211"})
        # Dry run by default
        res = enforce_spending_guard(
            endpoint="/v3/generation/text-to-model",
            payload={"prompt": "cat"},
            pricing=known,
            approved_spend=False,
        )
        assert res is not None
        self.assertTrue(res["dry_run"])

        # Approved known-cost requires max_credits >= estimated_credits
        with self.assertRaises(ToolInputError):
            enforce_spending_guard(
                endpoint="/v3/generation/text-to-model",
                payload={"prompt": "cat"},
                pricing=known,
                approved_spend=True,
                max_credits=None,
            )
        with self.assertRaises(ToolInputError):
            enforce_spending_guard(
                endpoint="/v3/generation/text-to-model",
                payload={"prompt": "cat"},
                pricing=known,
                approved_spend=True,
                max_credits=19,
            )
        with self.assertRaises(ToolInputError):
            enforce_spending_guard(
                endpoint="/v3/generation/text-to-model",
                payload={"prompt": "cat"},
                pricing=known,
                approved_spend=True,
                max_credits=float("inf"),
            )
        self.assertIsNone(
            enforce_spending_guard(
                endpoint="/v3/generation/text-to-model",
                payload={"prompt": "cat"},
                pricing=known,
                approved_spend=True,
                max_credits=20,
            )
        )

        # Unknown billing cannot be constrained by a local cap: fail closed.
        variable = estimate_operation_credits("unknown_operation", {})
        with self.assertRaises(ToolInputError):
            enforce_spending_guard(
                endpoint="/v3/models/convert",
                payload={"format": "FBX"},
                pricing=variable,
                approved_spend=True,
                max_credits=None,
            )
        with self.assertRaises(ToolInputError):
            enforce_spending_guard(
                endpoint="/v3/models/convert",
                payload={"format": "FBX"},
                pricing=variable,
                approved_spend=True,
                max_credits=50,
            )
        with self.assertRaises(ToolInputError):
            enforce_spending_guard(
                endpoint="/v3/models/convert",
                payload={"format": "FBX"},
                pricing=variable,
                approved_spend=True,
                max_credits=0,
            )
        with self.assertRaises(ToolError):
            enforce_spending_guard(
                endpoint="/v3/models/convert",
                payload={"format": "FBX"},
                pricing=variable,
                approved_spend="yes",
                max_credits=50,
            )


if __name__ == "__main__":
    unittest.main()
