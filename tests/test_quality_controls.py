"""Current V3 quality controls, upload ordering and actual HTTP body contracts.

All HTTP and upload methods are mocked; these tests never contact Tripo.
"""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from tripo_studio_mcp.app import build_application
from tripo_studio_mcp.client import TripoClient
from tripo_studio_mcp.config import AppConfig
from tripo_studio_mcp.protocol import ToolInputError
from tripo_studio_mcp.validators import (
    build_decimate_payload,
    build_image_to_model_payload,
    build_multiview_to_model_payload,
    build_rig_payload,
    build_segment_payload,
    build_smart_segment_payload,
    build_text_to_model_payload,
    build_texture_payload,
)
from tripo_studio_mcp.wire import to_wire_payload


class QualityControlsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.config = AppConfig.from_env({
            "TRIPO_OUTPUT_DIR": str(self.path / "outputs"),
            "TRIPO_STATE_DIR": str(self.path / "state"),
        })
        self.client = TripoClient(self.config)
        self.client.request_json = Mock(return_value={"task_id": "task-quality-fixture"})
        self.client.upload_image = Mock(return_value={"file_token": "file-image-fixture"})
        self.client.upload_model = Mock(return_value={"file_token": "file-model-fixture"})
        self.app = build_application(config=self.config, client=self.client)

    def call(self, name, args):
        return self.app.registry.get(name).handler(args)

    def image(self):
        image = self.path / "reference.png"
        image.write_bytes(b"fixture")
        return {"file_path": str(image)}

    def assert_no_network(self):
        self.client.request_json.assert_not_called()
        self.client.upload_image.assert_not_called()
        self.client.upload_model.assert_not_called()

    def test_generation_quality_options_reach_wire_with_independent_models(self):
        cases = [
            ("tripo_text_to_3d", {"prompt": "robot"}),
            ("tripo_image_to_3d", {"input": {"file_token": "file-front"}, "enable_image_autofix": True}),
            ("tripo_multiview_to_3d", {"front": {"file_token": "file-front"}, "back": {"file_token": "file-back"}}),
        ]
        for name, inputs in cases:
            with self.subTest(name=name):
                args = {**inputs, "model_version": "p2", "texture_version": "v3.5", "delight": True,
                        "export_orientation": "-y", "texture_quality": "fast", "export_uv": False}
                dry = self.call(name, args)
                body = dry["wire_payload"]
                self.assertTrue(dry["dry_run"])
                self.assertEqual(body["model"], "P2-20260801")
                self.assertEqual(body["texture_version"], "v3.5-20260815")
                self.assertTrue(body["delight"])
                self.assertEqual(body["export_orientation"], "-y")
                self.assertFalse(body["export_uv"])
                if name == "tripo_image_to_3d":
                    self.assertTrue(body["enable_image_autofix"])
                self.assertNotIn("model_version", body)
        self.assert_no_network()

    def test_delight_defaults_keep_omitted_and_explicit_versions_distinct(self):
        implicit = self.call("tripo_texture", {"input": {"task_id": "model"}})
        self.assertFalse(implicit["wire_payload"]["delight"])
        explicit = build_texture_payload({"input": {"task_id": "model"}, "model_version": "v3.5"})
        self.assertNotIn("delight", explicit)  # Explicit v3.5 uses the API's true default.
        for version in (None, "v3.0", "v3.5"):
            for delight in (True, False):
                args = {"input": {"task_id": "model"}, "delight": delight}
                if version is not None:
                    args["model_version"] = version
                self.assertIs(build_texture_payload(args)["delight"], delight)
        self.assert_no_network()

    def test_invalid_quality_types_and_retired_versions_fail_before_upload(self):
        image = self.image()
        invalid = [
            ("tripo_image_to_3d", {"input": image, "delight": "yes"}),
            ("tripo_image_to_3d", {"input": image, "enable_image_autofix": 1}),
            ("tripo_image_to_3d", {"input": image, "model_version": "v2.5"}),
            ("tripo_image_to_3d", {"input": image, "texture_version": "v2.5"}),
            ("tripo_image_to_3d", {"input": image, "texture_version": "v99"}),
            ("tripo_texture", {"input": {"task_id": "model"}, "model_version": "v2.5"}),
            ("tripo_texture", {"input": {"task_id": "model"}, "delight": 0}),
            ("tripo_texture", {"input": {"task_id": "model"}, "texture": False}),
            ("tripo_segment", {"input": {"task_id": "model"}, "model_version": "v1"}),
        ]
        for name, args in invalid:
            with self.subTest(name=name, args=args):
                with self.assertRaises(ToolInputError):
                    self.call(name, {**args, "approved_spend": True, "max_credits": 1000})
        self.assert_no_network()

    def test_pbr_and_parts_controls_do_not_silently_change_requested_output(self):
        geometry = build_text_to_model_payload({"prompt": "robot", "texture": False})
        self.assertFalse(geometry["pbr"])
        textured = build_text_to_model_payload({"prompt": "robot", "texture": False, "pbr": True})
        self.assertTrue(textured["texture"])
        valid = {"prompt": "robot", "generate_parts": True, "texture": False, "pbr": False}
        self.assertTrue(build_text_to_model_payload(valid)["generate_parts"])
        for override in ({"texture": True}, {"pbr": True}, {"quad": True}, {"smart_low_poly": True}):
            with self.assertRaises(ToolInputError):
                build_text_to_model_payload({**valid, **override})
        with self.assertRaises(ToolInputError):
            build_text_to_model_payload({"prompt": "robot", "generate_parts": True})

    def test_geometry_and_retopology_face_limits_match_topology(self):
        for model, standard_max in (("v3.1", 1500000), ("v3.0", 1000000)):
            for options, maximum in (({}, standard_max), ({"geometry_quality": "detailed"}, 2000000), ({"quad": True}, 150000)):
                build_text_to_model_payload({"prompt": "robot", "model_version": model, **options, "face_limit": maximum})
                with self.assertRaises(ToolInputError):
                    build_text_to_model_payload({"prompt": "robot", "model_version": model, **options, "face_limit": maximum + 1})
        for version in ("v3.0", "v2.0"):
            for quad, maximum in ((False, 20000), (True, 10000)):
                for faces in (500, maximum):
                    build_decimate_payload({"input": {"task_id": "model"}, "model_version": version, "quad": quad, "face_limit": faces})
                for faces in (499, maximum + 1):
                    with self.assertRaises(ToolInputError):
                        build_decimate_payload({"input": {"task_id": "model"}, "model_version": version, "quad": quad, "face_limit": faces})
        for version in ("v1.0", "v2.0"):
            for smart_uv in (True, False):
                with self.assertRaises(ToolInputError):
                    build_decimate_payload({"input": {"task_id": "model"}, "model_version": version, "face_limit": 5000, "smart_uv": smart_uv})

    def test_texture_prompt_exclusivity_and_multiview_requirements(self):
        invalid = [
            {"text": "metal", "image": {"file_token": "ref"}},
            {"style_image": {"file_token": "style"}},
            {"image": {"file_token": "ref"}, "style_image": {"file_token": "style"}},
            {"image": {"task_id": "task"}},
            {"images": [{"left": "left"}, {"back": "back"}]},
            {"images": [{"front": "front"}, {"front": "duplicate"}]},
            {"images": [{"front": "front"}, {"file_token": "mixed"}]},
            {"images": ["front", "left"]},
            {"images": [None, "left", "back", None]},
            {"images": ["front", None, None, None]},
        ]
        for prompt in invalid:
            with self.subTest(prompt=prompt), self.assertRaises(ToolInputError):
                build_texture_payload({"input": {"task_id": "model"}, "texture_prompt": prompt})

    def test_nested_texture_uploads_wait_for_approval_and_credit_cap(self):
        args = {"input": {"task_id": "model"}, "delight": True, "bake": False, "compress": "geometry",
                "texture_prompt": {"images": [{"back": self.image()}, {"front": "file-front"}]}}
        dry = self.call("tripo_texture", args)
        self.assertTrue(dry["wire_payload_pending_upload"])
        self.assert_no_network()
        with self.assertRaises(ToolInputError):
            self.call("tripo_texture", {**args, "approved_spend": True, "max_credits": 1})
        self.assert_no_network()
        self.call("tripo_texture", {**args, "approved_spend": True, "max_credits": 1000})
        self.client.upload_image.assert_called_once()
        body = self.client.request_json.call_args.kwargs["body"]
        self.assertEqual(body["texture_prompt"]["images"], [{"back": "file-image-fixture"}, {"front": "file-front"}])
        self.assertTrue(body["delight"])
        self.assertFalse(body["bake"])
        self.assertEqual(body["compress"], "geometry")

    def test_texture_style_and_sparse_positional_views_reach_http(self):
        for prompt, expected in (
            ({"text": "silver", "style_image": self.image()}, {"text": "silver", "style_image": {"file_token": "file-image-fixture"}}),
            ({"images": ["file-front", None, "file-back", ""]}, {"images": ["file-front", "", "file-back", ""]}),
        ):
            self.call("tripo_texture", {"input": {"task_id": "model"}, "texture_prompt": prompt,
                                        "approved_spend": True, "max_credits": 1000})
            self.assertEqual(self.client.request_json.call_args.kwargs["body"]["texture_prompt"], expected)

    def test_multiview_keyed_and_storage_refs_preserve_directions(self):
        args = {"inputs": [{"back": {"object": {"bucket": "bucket", "key": "back.png"}}}, {"front": "file-front"}]}
        payload = build_multiview_to_model_payload(args)
        body = to_wire_payload("/v3/generation/multiview-to-model", payload)
        self.assertEqual(body["inputs"], args["inputs"])
        self.assertNotIn("model_version", body)
        for bad in ([{"front": "front"}, {"front": "dup"}], ["front", None, None], [{"front": "front"}, "mixed"]):
            with self.assertRaises(ToolInputError):
                build_multiview_to_model_payload({"inputs": bad})

    def test_segmentation_mask_upload_is_image_and_ignored_options_are_described(self):
        args = {"input": {"task_id": "model"}, "ref_image": self.image(), "segmentation_granularity": "detailed", "split_by_connectivity": False}
        self.call("tripo_segment", args)
        self.assert_no_network()
        self.call("tripo_segment", {**args, "approved_spend": True, "max_credits": 1000})
        self.client.upload_image.assert_called_once()
        self.client.upload_model.assert_not_called()
        body = self.client.request_json.call_args.kwargs["body"]
        self.assertEqual(body["ref_image"], "file-image-fixture")
        self.assertEqual(body["segmentation_granularity"], "detailed")
        self.assertFalse(body["split_by_connectivity"])
        with self.assertRaises(ToolInputError):
            build_segment_payload({"input": {"task_id": "model"}, "segmentation_granularity": "fine"})

    def test_smart_segment_owned_tasks_and_hint(self):
        payload = build_smart_segment_payload({"input": {"task_id": "owned-task"}, "seg_type": "image", "hint": "head and armor"})
        self.assertEqual(payload["hint"], "head and armor")
        self.assertEqual(to_wire_payload("/v3/mesh/smartsegment", payload)["input"], "owned-task")
        bad = self.path / "mesh.obj"
        bad.write_text("fixture")
        with self.assertRaisesRegex(ToolInputError, "GLB"):
            build_smart_segment_payload({"input": {"file_path": str(bad)}, "seg_type": "model"})

    def test_all_rig_conventions_and_conversion_export_options_reach_http(self):
        for spec in ("actorcore", "unity", "unreal", "vrm", "mixamo", "tripo"):
            result = self.call("tripo_rig", {"input": {"task_id": "model"}, "spec": spec})
            self.assertEqual(result["wire_payload"]["spec"], spec)
        with self.assertRaises(ToolInputError):
            build_rig_payload({"input": {"task_id": "model"}, "rig_type": "quadruped", "spec": "vrm"})
        self.assert_no_network()
        self.call("tripo_convert", {"input": {"task_id": "model"}, "format": "FBX", "fbx_preset": "bake_scale",
                                     "texture_packaging": "zip", "animate_in_place": True, "export_orientation": "+y",
                                     "approved_spend": True, "max_credits": 1000})
        body = self.client.request_json.call_args.kwargs["body"]
        self.assertEqual(body["texture_packaging"], "zip")
        self.assertEqual(body["fbx_preset"], "bake_scale")
        self.assertTrue(body["animate_in_place"])

    def test_schemas_advertise_every_new_quality_parameter(self):
        props = lambda name: self.app.registry.get(name).input_schema["properties"]
        for name in ("tripo_text_to_3d", "tripo_image_to_3d", "tripo_multiview_to_3d"):
            self.assertTrue({"texture_version", "delight", "export_orientation"} <= props(name).keys())
        self.assertIn("enable_image_autofix", props("tripo_image_to_3d"))
        self.assertTrue({"delight", "compress", "bake"} <= props("tripo_texture").keys())
        self.assertNotIn("texture", props("tripo_texture"))
        self.assertTrue({"ref_image", "segmentation_granularity", "split_by_connectivity"} <= props("tripo_segment").keys())
        self.assertIn("hint", props("tripo_smart_segment"))
        self.assertTrue({"actorcore", "unity", "unreal", "vrm"} <= set(props("tripo_rig")["spec"]["enum"]))

    def test_image_quality_resolution_and_cost_planner_use_the_same_wire_options(self):
        for model, quality, expected in (
            ("chat_image_2", "high", 25),
            ("chat_image_2.5_flare", "xhigh", 30),
            ("chat_image_2.5_sunburst", "max", 50),
        ):
            for image in (False, True):
                with self.subTest(model=model, quality=quality, image=image):
                    args = {"prompt": "paint silver armor", "model": model,
                            "quality": quality, "resolution": "2048X2048"}
                    if image:
                        args["input"] = {"file_token": "file-reference"}
                    dry = self.call("tripo_generate_image", args)
                    self.assertEqual(dry["wire_payload"]["quality"], quality)
                    self.assertEqual(dry["wire_payload"]["size"], "2048x2048")
                    self.assertNotIn("resolution", dry["wire_payload"])
                    self.assertEqual(dry["pricing"]["estimated_credits"], expected)
                    planned = self.call("tripo_estimate_cost", {"steps": [{"tool": "tripo_generate_image", "arguments": args}]})
                    self.assertEqual(planned["steps"][0]["pricing"], dry["pricing"])
        self.assert_no_network()

    def test_image_quality_and_size_alias_fail_before_upload(self):
        image = self.image()
        for options in (
            {"model": "chat_image_2", "quality": "max"},
            {"model": "chat_image_2", "quality": "xhigh"},
            {"model": "chat_image_2.5_flare", "quality": "auto"},
            {"model": "chat_image_2.5_sunburst", "quality": True},
            {"model": "seedream_v5", "quality": "low"},
            {"model": "banana2", "quality": "high"},
            {"size": "2K", "resolution": "4K"},
        ):
            with self.subTest(options=options), self.assertRaises(ToolInputError):
                self.call("tripo_generate_image", {"prompt": "armor", "input": image,
                                                   **options, "approved_spend": True, "max_credits": 1000})
        self.assert_no_network()

    def test_image_quality_reaches_mocked_http_and_spending_cap(self):
        args = {"prompt": "armor", "input": self.image(), "model": "chat_image_2.5_sunburst",
                "quality": "MAX", "size": "2048x2048", "resolution": "2048X2048"}
        with self.assertRaises(ToolInputError):
            self.call("tripo_generate_image", {**args, "approved_spend": True, "max_credits": 49})
        self.assert_no_network()
        self.call("tripo_generate_image", {**args, "approved_spend": True, "max_credits": 50})
        body = self.client.request_json.call_args.kwargs["body"]
        self.assertEqual(body["quality"], "max")
        self.assertEqual(body["size"], "2048x2048")
        self.assertNotIn("resolution", body)
        self.client.upload_image.assert_called_once()

    def test_image_templates_and_legacy_pose_alias_reach_v3(self):
        for template in ("t_pose", "character_completion", "3d_enhance", "variants", "figure"):
            dry = self.call("tripo_generate_image", {"input": {"file_token": "file-reference"}, "template": template})
            self.assertEqual(dry["wire_payload"]["template"], template)
            self.assertNotIn("prompt", dry["wire_payload"])
        pose = self.call("tripo_generate_image", {"input": {"task_id": "owned-image"}, "t_pose": True})
        self.assertEqual(pose["wire_payload"]["template"], "t_pose")
        self.assertNotIn("t_pose", pose["wire_payload"])
        omitted = self.call("tripo_generate_image", {"prompt": "robot", "t_pose": False})
        self.assertNotIn("t_pose", omitted["wire_payload"])
        self.assert_no_network()
        for args in ({"template": "figure"}, {"t_pose": True}, {"input": {"file_token": "f"}, "template": "unknown"},
                     {"input": {"file_token": "f"}, "template": "figure", "t_pose": True}):
            with self.subTest(args=args), self.assertRaises(ToolInputError):
                self.call("tripo_generate_image", {"prompt": "robot", **args})

    def test_image_model_size_validation_and_custom_size_cost_range(self):
        for model, size in (("seedream_v5", "4K"), ("seedream_v4", "3K"), ("banana2", "1024x1024"),
                            ("banana", "4K"), ("chat_image_2", "1080x1920"), ("chat_image_2", "2K"),
                            ("chat_image_2", "3840x3840"), ("seedream_v5", "100x100")):
            with self.subTest(model=model, size=size), self.assertRaises(ToolInputError):
                self.call("tripo_generate_image", {"prompt": "robot", "model": model, "size": size})
        custom = self.call("tripo_generate_image", {"prompt": "robot", "model": "chat_image_2",
                                                     "quality": "high", "size": "1536x864"})
        self.assertIsNone(custom["pricing"]["estimated_credits"])
        self.assertEqual(custom["pricing"]["estimated_credits_max"], 40)
        self.assertEqual(custom["wire_payload"]["size"], "1536x864")
        self.assert_no_network()
