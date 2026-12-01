"""Cost planning must reuse execution contracts without any external effects."""

from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tripo_studio_mcp.app import build_application
from tripo_studio_mcp.config import AppConfig
from tripo_studio_mcp.protocol import ToolError, ToolInputError
from tripo_studio_mcp.security import offline_url_validation, validate_https_url
from test_tools_and_protocol import _RecordingClient, PAID_TOOL_SAMPLE_ARGS


class TestCostPlanner(unittest.TestCase):
    def test_local_inspection_plan_does_not_open_or_require_files(self):
        missing = str(Path(self.tmp.name) / "not-created.glb")
        with patch("tripo_studio_mcp.inspection_tools.inspect_glb", side_effect=AssertionError("Planning must not inspect")), \
             patch("pathlib.Path.open", side_effect=AssertionError("Planning must not open files")), \
             patch("socket.getaddrinfo", side_effect=AssertionError("Planning must not use DNS")):
            result = self.plan({"steps": [{"tool": "tripo_inspect_model", "arguments": {
                "file_path": missing, "compare_to_file_path": missing,
            }}], "budget_credits": 0, "studio_budget_credits": 0})
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["steps"][0]["billing_source"], "none")
        self.assertFalse(result["steps"][0]["files_inspected"])
        self.assertEqual(result["total"]["estimated_credits"], 0)
        self.assertEqual(self.client.calls, [])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        config = AppConfig.from_env({"TRIPO_STATE_DIR": self.tmp.name, "TRIPO_OUTPUT_DIR": self.tmp.name})
        self.client = _RecordingClient(config)
        self.app = build_application(config, client=self.client)
        self.plan = self.app.registry.get("tripo_estimate_cost").handler

    def test_all_paid_operations_use_same_validated_pricing(self):
        steps = [{"tool": name, "arguments": deepcopy(args)} for name, args in PAID_TOOL_SAMPLE_ARGS.items()]
        original = deepcopy(steps)
        with patch("socket.getaddrinfo", side_effect=AssertionError("No DNS in cost planning")):
            result = self.plan({"steps": steps})
        self.assertEqual(steps, original)
        self.assertTrue(result["dry_run"])
        self.assertEqual(len(result["steps"]), 16)
        for step in result["steps"]:
            expected = self.app.registry.get(step["tool"]).handler(PAID_TOOL_SAMPLE_ARGS[step["tool"]])
            self.assertEqual(step["pricing"], expected["pricing"])
        self.assertEqual(self.client.calls, [])

    def test_pipeline_total_and_budget_comparison(self):
        steps = [
            {"tool": "tripo_text_to_3d", "arguments": {"prompt": "robot", "texture": False}},
            {"tool": "tripo_image_to_3d", "arguments": {"input": {"file_token": "example-image"}}},
        ]
        result = self.plan({"steps": steps, "budget_credits": 40})
        self.assertEqual(result["total"]["estimated_credits"], 40)
        self.assertEqual(result["total"]["estimated_usd"], "0.40")
        self.assertEqual(result["budget_status"], "within_local_estimate")
        self.assertEqual(self.plan({"steps": steps, "budget_credits": 39})["budget_status"], "exceeds_local_estimate")
        self.assertEqual(self.client.calls, [])

    def test_spending_and_free_mutation_tools_cannot_be_invoked(self):
        for args in ({"approved_spend": True}, {"approved_spend": False}, {"max_credits": 100}):
            with self.subTest(args=args), self.assertRaises(ToolInputError):
                self.plan({"steps": [{"tool": "tripo_text_to_3d", "arguments": {"prompt": "robot", **args}}]})
        for name in ("tripo_upload_image", "tripo_import_model", "tripo_estimate_cost", "unknown"):
            with self.subTest(name=name), self.assertRaises(ToolInputError):
                self.plan({"steps": [{"tool": name, "arguments": {}}]})
        self.assertEqual(self.client.calls, [])

    def test_invalid_steps_budgets_and_misspelled_controls(self):
        invalid = [{}, {"steps": []}, {"steps": [None]}, {"steps": [{}]}]
        for args in invalid:
            with self.subTest(args=args), self.assertRaises(ToolInputError):
                self.plan(args)
        step = {"tool": "tripo_text_to_3d", "arguments": {"prompt": "robot"}}
        for budget in (True, -1, float("nan"), float("inf"), "40"):
            with self.subTest(budget=budget), self.assertRaises(ToolInputError):
                self.plan({"steps": [step], "budget_credits": budget})
        for args in ({"prompt": "robot", "deligth": True}, {"prompt": ""}):
            with self.assertRaises(ToolInputError):
                self.plan({"steps": [{"tool": "tripo_text_to_3d", "arguments": args}]})
        with self.assertRaises(ToolInputError):
            self.plan({"steps": [step] * 33})
        self.assertEqual(self.client.calls, [])

    def test_urls_and_local_files_are_not_fetched_or_uploaded(self):
        path = Path(self.tmp.name) / "reference.png"
        path.write_bytes(b"\x89PNG\r\n\x1a\nfixture")
        with patch("socket.getaddrinfo", side_effect=AssertionError("No DNS in cost planning")):
            result = self.plan({"steps": [
                {"tool": "tripo_image_to_3d", "arguments": {"input": {"url": "https://cdn.example.test/image.png"}}},
                {"tool": "tripo_image_to_3d", "arguments": {"input": {"file_path": str(path)}}},
            ]})
        self.assertEqual(result["network_requests"], 0)
        self.assertEqual(self.client.calls, [])
        self.assertTrue(result["steps"][1]["wire_payload_pending_upload"])

    def test_offline_dns_context_restores_live_validation_after_error(self):
        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.1", 443))]) as dns:
            with self.assertRaises(RuntimeError):
                with offline_url_validation():
                    validate_https_url("https://internal.example.test/model.glb")
                    dns.assert_not_called()
                    raise RuntimeError("exercise reset")
            with self.assertRaises(ToolError):
                validate_https_url("https://internal.example.test/model.glb")
            dns.assert_called_once()
        with offline_url_validation(), self.assertRaises(ToolError):
            validate_https_url("https://127.0.0.1/model.glb")

    def test_direct_dry_run_defers_dns_but_approved_execution_checks_it(self):
        tool = self.app.registry.get("tripo_image_to_3d").handler
        args = {"input": {"url": "https://private.example.test/input.png"}}
        with patch("socket.getaddrinfo", side_effect=AssertionError("Unexpected network")):
            self.assertTrue(tool(args)["dry_run"])
        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.1", 443))]):
            with self.assertRaises(ToolError):
                tool({**args, "approved_spend": True, "max_credits": 30})
        self.assertEqual(self.client.calls, [])

    def test_unknown_cost_is_not_summed_as_zero_or_declared_within_budget(self):
        # A future tariff can be unknown even when validation accepts an input.
        tool = self.app.registry.get("tripo_image_to_3d")
        with patch("tripo_studio_mcp.tools.estimate_operation_credits", return_value={
                "estimated_credits": None, "estimated_credits_min": 5,
                "estimated_credits_max": None,
            }):
            result = self.plan({"steps": [{"tool": tool.name, "arguments": {
                "input": {"file_token": "example"},
            }}], "budget_credits": 1000})
        self.assertIsNone(result["total"]["estimated_credits"])
        self.assertIsNone(result["total"]["estimated_usd"])
        self.assertEqual(result["budget_status"], "cannot_confirm")
        self.assertEqual(self.client.calls, [])

    def test_protocol_exposes_read_only_planner(self):
        descriptor = next(t for t in self.app.registry.list_tools() if t["name"] == "tripo_estimate_cost")
        self.assertTrue(descriptor["annotations"]["readOnlyHint"])
        response = self.app.server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "tripo_estimate_cost", "arguments": {"steps": [
                {"tool": "tripo_text_to_3d", "arguments": {"prompt": "robot", "texture": False}},
            ]},
        }})
        self.assertFalse(response["result"]["isError"])
        self.assertEqual(self.client.calls, [])
