"""Unit tests for M4 sheath_block_gate (includes )."""

from __future__ import annotations

import unittest

from cable_gauge_query.awg_gauge_lexer import AwgGaugeLexerService
from cable_gauge_query.core.cable_store import CalibrationError
from cable_gauge_query.flame_grade_norm import FlameGradeNormService
from cable_gauge_query.sheath_block_gate import CandidateSafetyProfile, SheathBlockGateService


class TestSheathBlockGate(unittest.TestCase):
    def setUp(self) -> None:
        self.lexer = AwgGaugeLexerService()
        self.flame = FlameGradeNormService()
        self.gate = SheathBlockGateService()

    def test_temperature_calibration_reduces_ece(self) -> None:
        """Uncalibrated overconfident logits have high ECE; temperature scaling lowers ECE."""
        # Overconfident logits with moderate error rate so T > 1 lowers ECE
        logits = [4.5, 4.0, 3.5, 3.0, -3.5, -4.0, 2.8, -2.5, 3.8, -3.2, 2.2, -2.1]
        labels = [1, 0, 1, 0, 0, 0, 1, 1, 1, 0, 1, 0]
        metrics = self.gate.calibrate_temperature(logits, labels)
        self.assertGreater(metrics["temperature"], 1.0)
        self.assertLess(metrics["ece_after"], metrics["ece_before"])

    def test_ood_query_triggers_explicit_rejection(self) -> None:
        """OOD nonsense query with high raw logit candidate must trigger OOD_REJECTED."""
        lexed = self.lexer.lex("超导量子光缆 XYZ-9999 0.0001mm2 太空级防辐射")
        flame_spec = self.flame.normalize(lexed)
        cands = [
            CandidateSafetyProfile(
                candidate_id="SKU-FAKE-HIGH",
                model_code="YJV",
                flame_tier=0,
                fire_survival_min=0,
                halogen_free=False,
                armored=False,
                raw_logit=5.5,  # naive sigmoid gives 0.996 confidence
                total_area_mm2=0.0001,
            )
        ]
        res = self.gate.evaluate(
            flame_spec,
            cands,
            total_area_mm2=lexed.total_copper_area_mm2,
            has_known_gauge=bool(lexed.cores),
        )
        self.assertTrue(res.ood_rejected)
        self.assertEqual(res.gate_status, "OOD_REJECTED")
        self.assertEqual(res.approved_candidates, ())
        self.assertEqual(res.block_slips[0].block_reason, "OOD_REJECTED")

    def test_low_flame_downgrade_emits_block_slip(self) -> None:
        lexed = self.lexer.lex("ZA-YJV 4x25+1x16 阻燃A级")
        flame_spec = self.flame.normalize(lexed)
        cands = [
            CandidateSafetyProfile(
                candidate_id="SKU-VV-4X25+1X16",
                model_code="VV",
                flame_tier=0,
                fire_survival_min=0,
                halogen_free=False,
                armored=False,
                raw_logit=4.6,
                total_area_mm2=116.0,
            ),
            CandidateSafetyProfile(
                candidate_id="SKU-WDZA-YJY-4X25+1X16",
                model_code="WDZA-YJY",
                flame_tier=4,
                fire_survival_min=0,
                halogen_free=True,
                armored=False,
                raw_logit=4.2,
                total_area_mm2=116.0,
            ),
        ]
        res = self.gate.evaluate(
            flame_spec,
            cands,
            total_area_mm2=lexed.total_copper_area_mm2,
            has_known_gauge=True,
        )
        self.assertEqual(res.approved_candidates, ("SKU-WDZA-YJY-4X25+1X16",))
        self.assertEqual(len(res.block_slips), 1)
        self.assertEqual(res.block_slips[0].candidate_id, "SKU-VV-4X25+1X16")
        self.assertEqual(res.block_slips[0].block_reason, "LOW_FLAME_DOWNGRADE_BLOCKED")

    def test_halogen_free_and_armor_downgrades_blocked(self) -> None:
        lexed = self.lexer.lex("WDZB-YJY23 3x70+2x35 低烟无卤 铠装")
        flame_spec = self.flame.normalize(lexed)
        cands = [
            CandidateSafetyProfile(
                candidate_id="SKU-ZB-YJV",
                model_code="ZB-YJV",
                flame_tier=3,
                fire_survival_min=0,
                halogen_free=False,
                armored=False,
                raw_logit=4.0,
                total_area_mm2=280.0,
            )
        ]
        res = self.gate.evaluate(
            flame_spec,
            cands,
            total_area_mm2=lexed.total_copper_area_mm2,
            has_known_gauge=True,
        )
        self.assertEqual(res.approved_candidates, ())
        violations = res.block_slips[0].violations
        self.assertTrue(any("HALOGEN_FREE_LOST" in v for v in violations))
        self.assertTrue(any("ARMOR_PROTECTION_LOST" in v for v in violations))

    def test_low_calibrated_confidence_triggers_soft_hold(self) -> None:
        lexed = self.lexer.lex("ZC-YJV 4x25+1x16")
        flame_spec = self.flame.normalize(lexed)
        cands = [
            CandidateSafetyProfile(
                candidate_id="SKU-WEAK",
                model_code="ZC-YJV",
                flame_tier=2,
                fire_survival_min=0,
                halogen_free=False,
                armored=False,
                raw_logit=-0.1,
                total_area_mm2=116.0,
            )
        ]
        res = self.gate.evaluate(
            flame_spec,
            cands,
            total_area_mm2=lexed.total_copper_area_mm2,
            has_known_gauge=True,
        )
        self.assertEqual(res.approved_candidates, ())
        self.assertEqual(res.block_slips[0].severity, "SOFT_HOLD")

    def test_invalid_calibration_input_raises_error(self) -> None:
        with self.assertRaises(CalibrationError):
            self.gate.calibrate_temperature([], [])
        with self.assertRaises(CalibrationError):
            self.gate.measure_ece([0.5], [1, 0])


if __name__ == "__main__":
    unittest.main()
