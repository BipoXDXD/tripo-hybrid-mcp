"""Offline tariff behavior and guard regression tests (no external requests)."""

from __future__ import annotations

import unittest

from tripo_studio_mcp.pricing import (
    PRICING_VERIFIED_AT,
    enforce_spending_guard,
    estimate_operation_credits,
    pricing_catalog_summary,
    validate_spending_args,
)
from tripo_studio_mcp.protocol import ToolInputError


class TestCurrentTariffs(unittest.TestCase):
    def estimate(self, operation: str, expected: int, **payload: object) -> dict:
        result = estimate_operation_credits(operation, payload)
        self.assertEqual(result["estimated_credits"], expected, result)
        self.assertEqual(result["estimated_credits_min"], expected)
        self.assertEqual(result["estimated_credits_max"], expected)
        self.assertEqual(result["estimated_usd"], f"{expected / 100:.2f}")
        return result

    def test_generation_h_and_p_models_and_texture_tiers(self) -> None:
        for model, text_base, image_base in (
            ("v3.1-20260211", 10, 20), ("v3.0-20250812", 10, 20),
            ("P1-20260311", 30, 40), ("P2-20260801", 100, 100),
        ):
            for operation, base in (("text_to_model", text_base), ("image_to_model", image_base), ("multiview_to_model", image_base)):
                for quality, increment in (("fast", 10), ("standard", 10), ("detailed", 20), ("extreme", 30)):
                    with self.subTest(model=model, operation=operation, quality=quality):
                        self.estimate(operation, base + increment, model_version=model, texture_quality=quality)
                self.estimate(operation, base, model_version=model, texture=False, pbr=False)

    def test_pbr_override_does_not_underestimate(self) -> None:
        result = self.estimate("image_to_model", 50, model_version="v3.1-20260211", texture=False, pbr=True, texture_quality="extreme")
        self.assertIn("pbr=true", result["assumptions"][0])

    def test_delight_is_documented_without_inventing_a_surcharge(self) -> None:
        off = self.estimate("texture", 20, texture_quality="detailed", delight=False)
        on = self.estimate("texture", 20, texture_quality="detailed", delight=True)
        self.assertFalse(off["breakdown"]["delight"]["effective"])
        self.assertTrue(on["breakdown"]["delight"]["effective"])
        self.assertIsNone(on["breakdown"]["delight"]["incremental_credits"])
        self.assertIn("No separate", on["breakdown"]["delight"]["note"])
        explicit = self.estimate("texture", 10, model_version="v3.5-20260815")
        self.assertTrue(explicit["breakdown"]["delight"]["effective"])
        omitted = self.estimate("texture", 10)
        self.assertFalse(omitted["breakdown"]["delight"]["effective"])
        self.assertTrue(self.estimate("text_to_model", 20, texture_version="v3.5-20260815")["breakdown"]["delight"]["effective"])

    def test_texture_tiers(self) -> None:
        for quality, cost in (("fast", 10), ("standard", 10), ("detailed", 20), ("extreme", 30)):
            self.estimate("texture", cost, texture_quality=quality)

    def test_convert_uses_only_published_nondefault_triggers(self) -> None:
        self.estimate("convert", 5, format="FBX")
        self.estimate("convert", 5, quad=False, flatten_bottom=False, flatten_bottom_threshold=0.01, texture_size=4096, texture_format="jpeg", pivot_to_center_bottom=False, scale_factor=1)
        for key, value in (("quad", True), ("face_limit", 10000), ("flatten_bottom", True), ("flatten_bottom_threshold", 0.02), ("texture_size", 2048), ("texture_format", "PNG"), ("pivot_to_center_bottom", True), ("scale_factor", 2)):
            with self.subTest(key=key):
                result = self.estimate("convert", 10, **{key: value})
                self.assertEqual(result["breakdown"]["advanced_triggers"], [key])
        self.estimate("convert", 5, bake=False, pack_uv=True, export_orientation="-y")

    def test_retopology_topology_and_smart_uv_prices(self) -> None:
        for model, tri, quad in (("v1.0", 10, 10), ("v2.0", 30, 30), ("v3.0", 35, 40)):
            self.estimate("decimate", tri, model_version=model)
            self.estimate("decimate", quad, model_version=model, quad=True)
        result = self.estimate("decimate", 35, model_version="v3.0", smart_uv=True)
        self.assertIn("does not change", result["assumptions"][0])
        self.estimate("smart_uv", 20)

    def test_parts_are_distinct_operations(self) -> None:
        self.estimate("text_to_model", 30, texture=False, pbr=False, generate_parts=True)
        self.estimate("segment", 40)
        self.estimate("mesh_complete", 50, part_names=["arm", "head"])
        self.estimate("mesh_complete", 30, completion_mode="quick_cap", part_names=["arm"])
        self.estimate("smart_segment", 85, seg_type="image")
        self.estimate("smart_segment", 55, seg_type="model")

    def test_fixed_generation_and_animation_formulas(self) -> None:
        self.estimate("image_to_splat", 30)
        self.estimate("image_to_multiview", 10)
        self.estimate("rig", 25)
        self.estimate("rig_check", 0)
        self.estimate("edit_multiview", 10, prompts=[{"view": "front"}, {"view": "back"}])
        self.estimate("retarget", 10, animation="preset:walk")
        self.estimate("retarget", 50, animations=["a", "b", "c", "d", "e"])
        for operation in ("edit_multiview", "retarget"):
            self.assertIsNone(estimate_operation_credits(operation, {})["estimated_credits_max"])

    def test_image_models_sizes_and_quality(self) -> None:
        for model, base, four_k in (("seedream_v4", 5, 5), ("seedream_v5", 5, 5), ("banana", 5, 5), ("banana2", 10, 15), ("banana_pro", 15, 20), ("chat_image_2", 10, 15), ("chat_image_2.5_flare", 10, 15), ("chat_image_2.5_sunburst", 10, 15)):
            self.estimate("text_to_image", base, model=model, size="2K")
            self.estimate("image_to_image", four_k, model=model, size="4K")
        for quality, one, two, four in (("high", 20, 25, 40), ("xhigh", 25, 30, 45), ("max", 30, 50, 50)):
            for size, cost in (("1K", one), ("2K", two), ("auto", two), ("4K", four)):
                self.estimate("text_to_image", cost, model="chat_image_2.5_flare", quality=quality, size=size)
        self.estimate("text_to_image", 25, model="chat_image_2", quality="high")
        self.assertIsNone(estimate_operation_credits("text_to_image", {"model": "chat_image_2", "quality": "xhigh"})["estimated_credits"])

    def test_custom_image_size_returns_range_and_maximum(self) -> None:
        result = estimate_operation_credits("text_to_image", {"model": "chat_image_2", "quality": "high", "size": "1536x864"})
        self.assertEqual(result["pricing_mode"], "documented_range")
        self.assertIsNone(result["estimated_credits"])
        self.assertEqual((result["estimated_credits_min"], result["estimated_credits_max"]), (20, 40))
        self.assertEqual((result["estimated_usd_min"], result["estimated_usd_max"]), ("0.20", "0.40"))
        with self.assertRaises(ToolInputError):
            self.guard(result, approved_spend=True, max_credits=25)
        self.assertIsNone(self.guard(result, approved_spend=True, max_credits=40))

    def test_provenance_and_unknown_cost_are_explicit(self) -> None:
        result = self.estimate("image_to_splat", 30)
        self.assertEqual(result["pricing_verified_at"], PRICING_VERIFIED_AT)
        self.assertEqual(result["quote_validity"], "snapshot_not_live_quote")
        self.assertEqual(result["budget_guarantee"], "local_estimate_only")
        self.assertIn("billing", result["sources"][1])
        self.assertIn("not sent", result["notice"])
        self.assertEqual(pricing_catalog_summary()["usd_per_credit"], "0.01")
        for operation, payload in (("unknown", {}), ("text_to_model", {"model_version": "v2.5-20250123"}), ("texture", {"model_version": "v2.5-20250123"}), ("text_to_image", {"model": "chat_image_1.5"})):
            unknown = estimate_operation_credits(operation, payload)
            self.assertIsNone(unknown["estimated_credits"])
            self.assertIsNone(unknown["estimated_credits_max"])
            self.assertTrue(unknown["unknowns"])
            dry = self.guard(unknown)
            self.assertIn("blocked", dry["hint"])
            for cap in (None, 1000000):
                with self.assertRaises(ToolInputError):
                    self.guard(unknown, approved_spend=True, max_credits=cap)

    @staticmethod
    def guard(pricing: dict, **options: object) -> dict | None:
        return enforce_spending_guard(endpoint="/paid", payload={}, pricing=pricing, **options)

    def test_numeric_guard_bypasses_fail_closed(self) -> None:
        for value in (True, False, "25", float("nan"), float("inf"), -float("inf"), 0, -1, 10**1000):
            with self.subTest(cap=value):
                with self.assertRaises(ToolInputError):
                    validate_spending_args(approved_spend=True, max_credits=value)
        for field in ("estimated_credits", "estimated_credits_min", "estimated_credits_max"):
            for value in (True, "1", float("nan"), float("inf"), -1, 10**1000):
                with self.subTest(field=field, value=value):
                    bad = {"estimated_credits": 10, "estimated_credits_min": 10, "estimated_credits_max": 10, field: value}
                    with self.assertRaises(ToolInputError):
                        self.guard(bad, approved_spend=True, max_credits=100)
        with self.assertRaises(ToolInputError):
            self.guard({"estimated_credits": 10, "estimated_credits_max": 5}, approved_spend=True, max_credits=100)
        for key in ("texture", "pbr", "quad", "delight"):
            with self.assertRaises(ToolInputError):
                estimate_operation_credits("text_to_model", {key: 1})


if __name__ == "__main__":
    unittest.main()
