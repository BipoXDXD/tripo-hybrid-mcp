"""Offline Studio rules: no OpenAPI or USD estimates in the Studio ledger."""

import unittest

from tripo_studio_mcp.studio_pricing import (
    STUDIO_FREE_MUTATIONS, STUDIO_PAID_OPERATIONS, STUDIO_TOOL_OPERATIONS,
    STUDIO_PRICING_SOURCE, get_studio_pricing,
)


class TestStudioPricing(unittest.TestCase):
    def test_every_selected_operation_has_a_separate_studio_ledger(self):
        self.assertEqual(len(STUDIO_TOOL_OPERATIONS), 28)
        for operation in STUDIO_TOOL_OPERATIONS:
            with self.subTest(operation=operation):
                result = get_studio_pricing(operation)
                self.assertEqual(result["origin"], "studio")
                self.assertEqual(result["billing_source"], "studio_subscription")
                self.assertEqual(result["currency"], "studio_credits")
                self.assertEqual(result["source_url"], STUDIO_PRICING_SOURCE)
                self.assertNotIn("usd", result)
                self.assertNotIn("estimated_usd", result)
                self.assertIn("not verify", " ".join(result["assumptions"]))

    def test_known_feature_references_are_not_remote_caps(self):
        for name, args, expected in (
            ("generate_pbr", {}, 5),
            ("upscale_image", {}, 10),
            ("texture_upscale", {"texture_quality": "detailed"}, 10),
            ("retarget_model", {"motion_source": "user_generated"}, 10),
        ):
            with self.subTest(name=name):
                result = get_studio_pricing(name, args)
                self.assertEqual(result["reference_credits"], expected)
                self.assertEqual(result["reference_cap_credits"], expected)
                self.assertEqual(result["cost_status"], "reference")
                self.assertIsNone(result["upper_bound_credits"])

    def test_motion_never_invents_a_billing_unit_or_total(self):
        for segments in (1, 5):
            result = get_studio_pricing("text_to_motion", {"segments": [
                {"prompt": "walk", "duration_seconds": 10}
            ] * segments})
            self.assertEqual(result["reference_credits"], 20)
            self.assertEqual(result["cost_status"], "unknown")
            self.assertIsNone(result["reference_cap_credits"])
            self.assertIsNone(result["upper_bound_credits"])
            self.assertIsNone(result["billing_unit"])

    def test_custom_motion_retarget_has_its_own_per_task_reference(self):
        result = get_studio_pricing("tripo_studio_retarget_model", {"motion_source": "user_generated"})
        self.assertEqual(result["reference_credits"], 10)
        self.assertEqual(result["reference_cap_credits"], 10)
        self.assertEqual(result["billing_unit"], "per_task")
        self.assertIsNone(result["upper_bound_credits"])
        self.assertIn("tripo_animate", " ".join(result["assumptions"]))

    def test_8k_requires_confirmation_instead_of_a_guessed_cap(self):
        result = get_studio_pricing("texture_upscale", {"texture_quality": "extreme"})
        self.assertEqual(result["reference_credits"], 10)
        self.assertIsNone(result["reference_cap_credits"])
        self.assertEqual(result["cost_status"], "unknown")
        self.assertIn("8K-only-Max", " ".join(result["assumptions"]))

    def test_non_credit_features_do_not_promise_entitlements(self):
        for operation in STUDIO_FREE_MUTATIONS:
            with self.subTest(operation=operation):
                result = get_studio_pricing(operation)
                self.assertEqual(result["reference_credits"], 0)
                self.assertEqual(result["cost_status"], "non_credit")
        self.assertIn("quota", " ".join(get_studio_pricing("export_model")["assumptions"]))
        self.assertIn("refund", " ".join(get_studio_pricing("cancel_model_task")["assumptions"]))

    def test_reads_are_distinct_from_mutations_and_missing_rules_are_unknown(self):
        reads = set(STUDIO_TOOL_OPERATIONS) - STUDIO_PAID_OPERATIONS - STUDIO_FREE_MUTATIONS
        self.assertEqual(len(reads), 16)
        for name in reads:
            self.assertEqual(get_studio_pricing(name)["cost_status"], "read_only")
        unknown = get_studio_pricing("future_operation")
        self.assertEqual(unknown["cost_status"], "unknown")
        self.assertIsNone(unknown["reference_credits"])

    def test_names_and_mutability_do_not_change_the_reference(self):
        for name in ("generate_pbr", "tripo_generate_pbr", "tripo_studio_generate_pbr"):
            self.assertEqual(get_studio_pricing(name)["reference_credits"], 5)
        first = get_studio_pricing("generate_pbr")
        first["assumptions"].clear()
        self.assertTrue(get_studio_pricing("generate_pbr")["assumptions"])


if __name__ == "__main__":
    unittest.main()
