"""Cross-provider contracts: no billing fallback, mixed wallets, real protocol errors."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from tripo_studio_mcp.app import build_application
from tripo_studio_mcp.config import AppConfig
from tripo_studio_mcp.protocol import ToolError, ToolInputError
from test_tools_and_protocol import _RecordingClient
from test_studio_tools import _Client

UUID = "12345678-1234-4234-8234-123456789abc"

class TestHybridIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = AppConfig.from_env({"TRIPO_STATE_DIR": self.tmp.name, "TRIPO_OUTPUT_DIR": self.tmp.name})
        self.api = _RecordingClient(self.config)
        self.studio = _Client()
        self.app = build_application(self.config, client=self.api, studio_client=self.studio, studio_enabled=True)

    def test_routes_cover_all_39_studio_operations_with_custom_motion_exception(self):
        result = self.app.registry.get("tripo_hybrid_routes").handler({})
        self.assertEqual(len(self.app.registry.names()), 60)
        self.assertFalse(result["automatic_provider_fallback"])
        covered = set(result["studio_operations_served_by_api"])
        covered.update("tripo_" + name.removeprefix("tripo_studio_") for name in result["studio"]["tools"])
        snapshot = json.loads((Path(__file__).parents[1] / "src/tripo_studio_mcp/data/studio_tools.json").read_text())
        self.assertEqual(covered, {tool["name"] for tool in snapshot["tools"]})
        self.assertEqual(result["motion_routes"]["preset_animation"], "tripo_animate")
        self.assertEqual(result["motion_routes"]["studio_user_generated_motion"], "tripo_studio_retarget_model")
        self.assertEqual(self.api.calls + self.studio.calls, [])

    def test_mixed_wallet_planner_is_offline_and_never_invokes_studio_reads(self):
        steps = [
            {"tool": "tripo_text_to_3d", "arguments": {"prompt": "robot", "texture": False}},
            {"tool": "tripo_studio_generate_pbr", "arguments": {"source_model_id": UUID, "idempotency_key": "test-plan-pbr"}},
            {"tool": "tripo_studio_list_model_assets", "arguments": {}},
        ]
        with patch("socket.getaddrinfo", side_effect=AssertionError("DNS forbidden")):
            result = self.app.registry.get("tripo_estimate_cost").handler({"steps": steps, "budget_credits": 10, "studio_budget_credits": 5})
        self.assertIsNone(result["total"])
        self.assertEqual(result["totals_by_billing_source"]["api_credits"]["estimated_credits"], 10)
        self.assertEqual(result["totals_by_billing_source"]["studio_subscription"]["reference_estimate_credits"], 5)
        self.assertEqual(result["studio_budget_status"], "within_reference_estimate")
        self.assertEqual(self.api.calls + self.studio.calls, [])
        for field in ("approved_write", "approved_spend", "accept_unknown_cost", "max_credits"):
            with self.subTest(field=field), self.assertRaises(ToolInputError):
                self.app.registry.get("tripo_estimate_cost").handler({"steps": [{"tool": steps[1]["tool"], "arguments": {**steps[1]["arguments"], field: True}}]})

    def test_unknown_studio_cost_does_not_become_zero_or_usd(self):
        result = self.app.registry.get("tripo_estimate_cost").handler({"steps": [{
            "tool": "tripo_studio_texture_upscale", "arguments": {
                "source_model_id": UUID, "idempotency_key": "plan-extreme", "texture_quality": "extreme"}}], "studio_budget_credits": 10000})
        total = result["totals_by_billing_source"]["studio_subscription"]
        self.assertIsNone(total["reference_estimate_credits"])
        self.assertIsNone(total["actual_charge_upper_bound"])
        self.assertFalse(total["usd_conversion_available"])
        self.assertEqual(result["studio_budget_status"], "cannot_confirm")
        self.assertEqual(self.api.calls + self.studio.calls, [])

    def test_remote_errors_are_mcp_errors_and_keep_recovery_data(self):
        self.studio.response = {"isError": True, "content": [{"type": "text", "text": "rejected"}], "structuredContent": {"recovery": {"idempotency_key": "example"}}}
        result = self.app.server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "tripo_studio_list_model_assets", "arguments": {}}})["result"]
        self.assertTrue(result["isError"])
        envelope = json.loads(result["content"][0]["text"])
        self.assertEqual(envelope["response"]["structuredContent"]["recovery"]["idempotency_key"], "example")
        self.assertEqual(self.api.calls, [])

    def test_api_failure_does_not_invoke_studio(self):
        with patch.object(self.api, "post_operation", side_effect=ToolError("API unavailable")):
            with self.assertRaises(ToolError):
                self.app.registry.get("tripo_text_to_3d").handler({"prompt": "robot", "approved_spend": True, "max_credits": 20})
        self.assertEqual(self.studio.calls, [])

    def test_api_only_works_with_site_packages_disabled(self):
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src"), "TRIPO_STATE_DIR": self.tmp.name}
        process = subprocess.run([sys.executable, "-S", "-m", "tripo_studio_mcp", "--api-only", "--list-tools"], env=env, capture_output=True, text=True, check=True)
        catalog = json.loads(process.stdout)
        self.assertEqual(catalog["count"], 31)
        self.assertEqual(catalog["version"], "1.3.0")
        self.assertFalse(any(tool["name"].startswith("tripo_studio_") for tool in catalog["tools"]))
