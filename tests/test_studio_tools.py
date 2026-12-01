"""All 28 Studio contracts exercised with a fake transport; no paid network I/O."""

from copy import deepcopy
import builtins
import json
import unittest
from unittest.mock import patch

from tripo_studio_mcp.protocol import ToolError, ToolInputError
from tripo_studio_mcp.studio_pricing import (
    STUDIO_FREE_MUTATIONS, STUDIO_PAID_OPERATIONS, STUDIO_TOOL_OPERATIONS,
)
from tripo_studio_mcp.studio_tools import (
    build_studio_tools, load_studio_descriptors, plan_studio_operation,
    validate_studio_arguments,
)

_UUID = "12345678-1234-4234-8234-123456789abc"


def _sample(schema):
    if "enum" in schema:
        return schema["enum"][0]
    kind = schema.get("type")
    if kind == "object":
        return {name: _sample(schema["properties"][name])
                for name in schema.get("required", [])}
    if kind == "array":
        return [_sample(schema["items"]) for _ in range(schema.get("minItems", 1))]
    if kind in ("integer", "number"):
        return schema.get("minimum", 1)
    if kind == "boolean":
        return False
    if schema.get("format") == "uuid":
        return _UUID
    return "x" * max(1, schema.get("minLength", 1))


class _Client:
    def __init__(self):
        self.calls = []
        self.response = {
            "content": [{"type": "text", "text": "result"}],
            "structuredContent": {"task": {"task_id": _UUID, "status": "accept"}},
            "isError": False,
        }
        self.error = None

    def call_tool(self, name, arguments):
        self.calls.append((name, deepcopy(arguments)))
        if self.error:
            raise self.error
        return deepcopy(self.response)


class TestStudioToolContracts(unittest.TestCase):
    def setUp(self):
        self.client = _Client()
        self.tools = {tool.name: tool for tool in build_studio_tools(self.client)}
        self.descriptors = {item["name"]: item for item in load_studio_descriptors()}

    def args(self, operation):
        schema = self.descriptors[f"tripo_{operation}"]["inputSchema"]
        args = _sample(schema)
        if operation in {"split_image", "upscale_image"}:
            args["image_id"] = _UUID
        if operation == "retarget_model":
            args.update(motion_source="user_generated", motion_id=_UUID)
        return args

    def tool(self, operation):
        return self.tools[f"tripo_studio_{operation}"]

    def approved(self, operation):
        args = self.args(operation)
        if operation in STUDIO_PAID_OPERATIONS:
            args["approved_spend"] = True
            if operation == "text_to_motion":
                args["accept_unknown_cost"] = True
            else:
                args["max_credits"] = 10
        elif operation in STUDIO_FREE_MUTATIONS:
            args["approved_write"] = True
        return args

    def test_exact_selection_preserves_native_schemas_and_annotations(self):
        self.assertEqual(len(self.tools), 28)
        forbidden = {"text_to_model", "image_to_model", "multiview_to_model", "texture_model"}
        self.assertFalse(forbidden & set(STUDIO_TOOL_OPERATIONS))
        for operation in STUDIO_TOOL_OPERATIONS:
            with self.subTest(operation=operation):
                tool = self.tool(operation)
                original = self.descriptors[f"tripo_{operation}"]
                schema = deepcopy(tool.input_schema)
                expected_controls = set()
                if operation in STUDIO_PAID_OPERATIONS:
                    expected_controls = {"approved_spend", "max_credits", "accept_unknown_cost"}
                elif operation in STUDIO_FREE_MUTATIONS:
                    expected_controls = {"approved_write"}
                self.assertEqual(set(schema["properties"]) - set(original["inputSchema"]["properties"]), expected_controls)
                for name in expected_controls:
                    del schema["properties"][name]
                if operation == "retarget_model":
                    restriction = schema.pop("allOf")
                    self.assertEqual(restriction, [{"properties": {
                        "motion_source": {"const": "user_generated"},
                        "motion_id": {"format": "uuid", "minLength": 36, "maxLength": 36},
                    }}])
                self.assertEqual(schema, original["inputSchema"])
                self.assertEqual(tool.annotations, original["annotations"])

    def test_all_writes_default_to_dry_run_without_transport(self):
        for operation in STUDIO_PAID_OPERATIONS | STUDIO_FREE_MUTATIONS:
            with self.subTest(operation=operation):
                args = self.args(operation)
                result = self.tool(operation).handler(args)
                self.assertTrue(result["dry_run"])
                self.assertEqual(result["arguments"], args)
                self.assertEqual(result["origin"], "studio")
                self.assertEqual(result["billing_source"], "studio_subscription")
        self.assertEqual(self.client.calls, [])

    def test_all_28_forward_native_arguments_once_and_strip_local_controls(self):
        for operation in STUDIO_TOOL_OPERATIONS:
            with self.subTest(operation=operation):
                args = self.approved(operation)
                original = deepcopy(args)
                result = self.tool(operation).handler(args)
                self.assertFalse(result["dry_run"])
                self.assertFalse(result["isError"])
                self.assertEqual(result["response"], self.client.response)
                self.assertEqual(args, original)
                self.assertEqual(self.client.calls[-1], (f"tripo_{operation}", self.args(operation)))
        self.assertEqual(len(self.client.calls), 28)

    def test_all_28_can_be_planned_offline_including_reads(self):
        for operation in STUDIO_TOOL_OPERATIONS:
            with self.subTest(operation=operation):
                args = self.args(operation)
                result = plan_studio_operation(f"tripo_{operation}", args)
                self.assertTrue(result["dry_run"])
                self.assertEqual(result["arguments"], args)
                self.assertEqual(result["remote_tool"], f"tripo_{operation}")
                result["arguments"].clear()
                self.assertEqual(args, self.args(operation))
        self.assertEqual(self.client.calls, [])

    def test_planner_rejects_authorization_controls_and_unsupported_tools(self):
        args = self.args("generate_pbr") | {"approved_spend": True}
        with self.assertRaises(ToolInputError):
            plan_studio_operation("generate_pbr", args)
        with self.assertRaises(ToolInputError):
            plan_studio_operation("text_to_model", {})
        with self.assertRaises(ToolInputError):
            validate_studio_arguments("future_operation", {})

    def test_all_28_reject_unknown_arguments_before_transport(self):
        for operation in STUDIO_TOOL_OPERATIONS:
            with self.subTest(operation=operation):
                with self.assertRaises(ToolInputError):
                    self.tool(operation).handler(self.approved(operation) | {"unexpected": "secret"})
        self.assertEqual(self.client.calls, [])

    def test_required_fields_of_every_schema_are_enforced(self):
        for operation in STUDIO_TOOL_OPERATIONS:
            schema = self.descriptors[f"tripo_{operation}"]["inputSchema"]
            for name in schema.get("required", []):
                with self.subTest(operation=operation, missing=name):
                    args = self.approved(operation)
                    del args[name]
                    with self.assertRaises(ToolInputError):
                        self.tool(operation).handler(args)
        self.assertEqual(self.client.calls, [])

    def test_schema_ranges_uuid_and_nested_motion_shape(self):
        cases = [
            ("get_model_task", {"task_id": "z" * 36}),
            ("list_model_assets", {"page_size": 51}),
            ("list_model_tasks", {"page_size": True}),
            ("create_image_upload_grant", {"content_type": "image/png", "size_bytes": 0}),
            ("create_model_upload_grant", {"format": "GLB", "size_bytes": 1}),
            ("text_to_motion", self.args("text_to_motion") | {"segments": []}),
            ("text_to_motion", self.args("text_to_motion") | {"segments": [{"prompt": "walk", "duration_seconds": 11}]}),
            ("text_to_motion", self.args("text_to_motion") | {"segments": [{"prompt": "walk", "duration_seconds": 2, "unexpected": 1}]}),
        ]
        for operation, args in cases:
            with self.subTest(operation=operation, args=args):
                with self.assertRaises(ToolInputError):
                    self.tool(operation).handler(args)
        self.assertEqual(self.client.calls, [])

    def test_nonfinite_numbers_and_padded_idempotency_keys_are_rejected(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            args = self.approved("generate_pbr") | {"max_credits": value}
            with self.assertRaises(ToolInputError):
                self.tool("generate_pbr").handler(args)
        for key in ("", " ", " key", "key "):
            with self.assertRaises(ToolInputError):
                self.tool("copy_model").handler(self.args("copy_model") | {"idempotency_key": key})
        self.assertEqual(self.client.calls, [])

    def test_cost_guards_do_not_allow_unknown_consent_to_bypass_known_reference(self):
        for operation, maximum in (("generate_pbr", 4), ("upscale_image", 9), ("texture_upscale", 9), ("retarget_model", 9)):
            for controls in ({"approved_spend": True}, {"approved_spend": True, "max_credits": maximum},
                             {"approved_spend": True, "accept_unknown_cost": True}):
                with self.subTest(operation=operation, controls=controls):
                    with self.assertRaises(ToolInputError):
                        self.tool(operation).handler(self.args(operation) | controls)
        self.assertEqual(self.client.calls, [])

    def test_custom_retarget_rejects_presets_in_wrapper_and_offline_planner(self):
        for values in (
            {"motion_source": "preset", "motion_id": "preset:biped:walk"},
            {"motion_source": "preset", "motion_id": _UUID},
            {"motion_source": "user_generated", "motion_id": "preset:biped:walk"},
        ):
            args = self.args("retarget_model") | values
            with self.subTest(values=values):
                with self.assertRaisesRegex(ToolInputError, "tripo_animate.*API.*presets"):
                    self.tool("retarget_model").handler(args)
                with self.assertRaisesRegex(ToolInputError, "tripo_animate.*API.*presets"):
                    plan_studio_operation("retarget_model", args)
        self.assertEqual(self.client.calls, [])

    def test_custom_retarget_requires_a_motion_asset_uuid(self):
        for motion_id in ("motion-asset", "z" * 36, "task_12345678", ""):
            args = self.args("retarget_model") | {"motion_id": motion_id}
            with self.subTest(motion_id=motion_id):
                with self.assertRaises(ToolInputError):
                    self.tool("retarget_model").handler(args)
                with self.assertRaises(ToolInputError):
                    validate_studio_arguments("retarget_model", args)
        self.assertEqual(self.client.calls, [])

    def test_custom_retarget_preserves_standalone_clip_delivery_and_recovery(self):
        self.client.response["structuredContent"] = {"task": {
            "task_id": _UUID, "status": "success", "retarget_result": {
                "model_id": _UUID, "animation_clip": "custom.fbx",
                "download_url": "https://assets.example/custom.fbx?signature=original",
                "expires_at": "2026-12-01T20:00:00Z",
            },
        }}
        result = self.tool("retarget_model").handler(self.approved("retarget_model"))
        self.assertEqual(result["response"], self.client.response)
        self.assertEqual(result["pricing"]["billing_unit"], "per_task")
        self.client.error = RuntimeError("private transport detail")
        failed = self.tool("retarget_model").handler(self.approved("retarget_model"))
        error = failed["response"]["structuredContent"]
        self.assertTrue(failed["isError"])
        self.assertEqual(error["creation_tool"], "tripo_retarget_model")
        self.assertEqual(error["recovery_tool"], "tripo_get_model_task_by_idempotency_key")
        self.assertEqual(len(self.client.calls), 2)

    def test_unknown_cost_requires_explicit_consent_and_cannot_check_a_hard_cap(self):
        cases = [("text_to_motion", self.args("text_to_motion")),
                 ("texture_upscale", self.args("texture_upscale") | {"texture_quality": "extreme"})]
        for operation, args in cases:
            for controls in ({"approved_spend": True},
                             {"approved_spend": True, "max_credits": 1000},
                             {"approved_spend": True, "accept_unknown_cost": True, "max_credits": 1000}):
                with self.subTest(operation=operation, controls=controls):
                    with self.assertRaises(ToolInputError):
                        self.tool(operation).handler(args | controls)
            result = self.tool(operation).handler(args | {"approved_spend": True, "accept_unknown_cost": True})
            self.assertFalse(result["dry_run"])
            self.assertIsNone(result["pricing"]["reference_cap_credits"])
        self.assertEqual(len(self.client.calls), 2)

    def test_wrong_authorization_types_do_not_authorize_any_write(self):
        for operation, key in (("generate_pbr", "approved_spend"), ("copy_model", "approved_write")):
            for value in (1, "true", None):
                with self.assertRaises(ToolInputError):
                    self.tool(operation).handler(self.args(operation) | {key: value})
        self.assertEqual(self.client.calls, [])

    def test_remote_errors_keep_action_identity_and_never_trigger_recovery_or_retry(self):
        self.client.response = {
            "isError": True,
            "content": [{"type": "text", "text": "concurrency_limit_reached"}],
            "structuredContent": {
                "error": "concurrency_limit_reached", "action": "wait_for_service",
                "recovery_tool": "tripo_get_model_task_by_idempotency_key",
                "task_id": _UUID, "idempotency_key": "intent-1",
                "admission_unconfirmed": True,
            },
        }
        result = self.tool("generate_pbr").handler(self.approved("generate_pbr"))
        self.assertTrue(result["isError"])
        self.assertEqual(result["response"], self.client.response)
        self.assertEqual(len(self.client.calls), 1)

    def test_error_redaction_does_not_remove_recovery_fields(self):
        self.client.response = {
            "isError": True,
            "content": [{"type": "text", "text": "Authorization: Bearer secret-value\nCookie: first=secret-value; second=secret-value\nhttps://assets.example/models/result.glb?signature=secret-value"}],
            "structuredContent": {"task_id": _UUID, "action": "recover_task", "access_token": "secret-value",
                                  "object_key": "secret-value", "nested": {"Cookie": "secret-value"}},
        }
        result = self.tool("generate_pbr").handler(self.approved("generate_pbr"))
        self.assertNotIn("secret-value", json.dumps(result))
        self.assertEqual(result["response"]["structuredContent"]["task_id"], _UUID)
        self.assertEqual(result["response"]["structuredContent"]["action"], "recover_task")
        self.assertIn("/models/result.glb", json.dumps(result))

    def test_success_preserves_signed_delivery_urls_and_upload_grants(self):
        self.client.response["structuredContent"] = {
            "model_url": "https://assets.example/model.glb?signature=secret",
            "upload_grant": {"upload_url": "https://assets.example/upload?token=secret", "object_key": "opaque-original"},
        }
        result = self.tool("get_model_asset").handler(self.args("get_model_asset"))
        self.assertEqual(result["response"], self.client.response)

    def test_transport_exception_is_sanitized_without_consuming_the_original_key(self):
        self.client.error = RuntimeError("Authorization: Bearer secret; https://private.example/file?token=secret")
        args = self.approved("generate_pbr") | {"idempotency_key": "original-intent"}
        result = self.tool("generate_pbr").handler(args)
        self.assertTrue(result["isError"])
        self.assertNotIn("secret", json.dumps(result))
        error = result["response"]["structuredContent"]
        self.assertEqual(error["idempotency_key"], "original-intent")
        self.assertEqual(error["creation_tool"], "tripo_generate_pbr")
        self.assertEqual(error["action"], "recover_task")
        self.assertEqual(error["recovery_tool"], "tripo_get_model_task_by_idempotency_key")
        self.assertEqual(len(self.client.calls), 1)

    def test_transport_read_failure_does_not_describe_unconfirmed_writes(self):
        self.client.error = RuntimeError("private details")
        result = self.tool("get_model_task").handler(self.args("get_model_task"))
        self.assertTrue(result["isError"])
        self.assertEqual(result["response"]["structuredContent"]["action"], "report_only")
        self.assertNotIn("charging", json.dumps(result["response"]))
        self.assertEqual(len(self.client.calls), 1)

    def test_missing_optional_dependency_blocks_only_studio_execution(self):
        real_import = builtins.__import__

        def without_jsonschema(name, *args, **kwargs):
            if name.startswith("jsonschema"):
                raise ImportError("offline missing dependency")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=without_jsonschema):
            self.assertEqual(len(build_studio_tools(self.client)), 28)
            with self.assertRaisesRegex(ToolError, "optional studio dependencies"):
                self.tool("get_model_task").handler(self.args("get_model_task"))
        self.assertEqual(self.client.calls, [])


if __name__ == "__main__":
    unittest.main()
