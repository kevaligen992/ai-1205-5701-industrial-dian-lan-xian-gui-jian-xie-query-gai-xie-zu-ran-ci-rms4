"""Unit tests for M5 ampacity_match_scorer (includes )."""

from __future__ import annotations

import math
import unittest

from cable_gauge_query.ampacity_match_scorer import AmpacityMatchScorerService, SkuCandidate
from cable_gauge_query.awg_gauge_lexer import AwgGaugeLexerService
from cable_gauge_query.cable_syngraph import SynonymGraphService
from cable_gauge_query.core.cable_store import CalibrationError
from cable_gauge_query.flame_grade_norm import FlameGradeNormService
from cable_gauge_query.sheath_block_gate import CandidateSafetyProfile, SheathBlockGateService


class TestAmpacityMatchScorer(unittest.TestCase):
    def setUp(self) -> None:
        self.scorer = AmpacityMatchScorerService()
        self.lexer = AwgGaugeLexerService()
        self.flame = FlameGradeNormService()
        self.syngraph = SynonymGraphService()
        self.gate = SheathBlockGateService()

    def test_extreme_logits_online_softmax_matches_decimal_oracle(self) -> None:
        """Logits +/-500 and +/-800 overflow naive math.exp; online softmax matches 50-digit Decimal <1e-6."""
        extreme_500 = [500.0, 498.5, -500.0, 120.0, -450.0]
        extreme_800 = [800.0, 798.5, -800.0, 120.0, -450.0]
        # Anti-naive check: naive math.exp(800.0) raises OverflowError
        with self.assertRaises(OverflowError):
            _ = [math.exp(v) for v in extreme_800]

        for vec in (extreme_500, extreme_800):
            res = self.scorer.stable_softmax(vec)
            probs = res["probs"]
            self.assertTrue(all(math.isfinite(p) for p in probs))
            self.assertAlmostEqual(sum(probs), 1.0, places=9)

            err = self.scorer.oracle_compare(vec)
            self.assertLess(err["logsumexp_abs_err"], 1e-6)
            self.assertLess(err["max_prob_abs_err"], 1e-6)

    def test_negative_extreme_underflow_logits_stay_finite(self) -> None:
        neg_logits = [-500.0, -501.0, -499.0]
        err = self.scorer.oracle_compare(neg_logits)
        self.assertLess(err["logsumexp_abs_err"], 1e-6)
        self.assertLess(err["max_prob_abs_err"], 1e-6)

    def test_non_finite_logits_raise_calibration_error(self) -> None:
        with self.assertRaises(CalibrationError):
            self.scorer.stable_softmax([1.0, float("nan")])
        with self.assertRaises(CalibrationError):
            self.scorer.stable_softmax([])

    def test_ampacity_deficit_penalizes_undersized_cable(self) -> None:
        lexed = self.lexer.lex("WDZA-YJY 4x25+1x16")
        flame_spec = self.flame.normalize(lexed)
        tree = self.syngraph.build_rewrite_tree(lexed, flame_spec)
        cands = [
            SkuCandidate("SKU-ADEQUATE", "YJY", "WDZA", 4, 0, True, False, "Cu", ((4, 25.0), (1, 16.0)), "0.6/1", 124.0, 4.0, 18.0),
            SkuCandidate("SKU-DEFICIT", "YJY", "WDZA", 4, 0, True, False, "Cu", ((4, 25.0), (1, 16.0)), "0.6/1", 85.0, 4.2, 22.0),
        ]
        profiles = [
            CandidateSafetyProfile(s.sku_id, "WDZA-YJY", s.flame_tier, s.fire_survival_min, s.halogen_free, s.armored, s.base_logit, 116.0)
            for s in cands
        ]
        gate_res = self.gate.evaluate(flame_spec, profiles, total_area_mm2=116.0, has_known_gauge=True)
        scored = self.scorer.score(
            query_cores=lexed.cores,
            query_conductor=lexed.conductor_material,
            required_ampacity_a=115.0,
            rewrite_tree=tree,
            gate_result=gate_res,
            candidates=cands,
        )
        self.assertEqual(scored.ranked_matches[0].sku_id, "SKU-ADEQUATE")
        self.assertIn("AMPACITY_DEFICIT", scored.ranked_matches[1].diagnostics)

    def test_rrf_ranking_is_invariant_to_bm25_constant_scaling(self) -> None:
        lexed = self.lexer.lex("ZC-YJV 4x25+1x16")
        flame_spec = self.flame.normalize(lexed)
        tree = self.syngraph.build_rewrite_tree(lexed, flame_spec)

        def _run_with_scale(scale: float) -> list[str]:
            cands = [
                SkuCandidate("SKU-A", "YJV", "ZC", 2, 0, False, False, "Cu", ((4, 25.0), (1, 16.0)), "0.6/1", 120.0, 4.1, 12.0 * scale),
                SkuCandidate("SKU-B", "YJV", "ZC", 2, 0, False, False, "Cu", ((4, 25.0), (1, 16.0)), "0.6/1", 118.0, 3.8, 19.0 * scale),
            ]
            profiles = [
                CandidateSafetyProfile(s.sku_id, "ZC-YJV", s.flame_tier, s.fire_survival_min, s.halogen_free, s.armored, s.base_logit, 116.0)
                for s in cands
            ]
            gate_res = self.gate.evaluate(flame_spec, profiles, total_area_mm2=116.0, has_known_gauge=True)
            scored = self.scorer.score(
                query_cores=lexed.cores,
                query_conductor=lexed.conductor_material,
                required_ampacity_a=110.0,
                rewrite_tree=tree,
                gate_result=gate_res,
                candidates=cands,
            )
            return [m.sku_id for m in scored.ranked_matches]

        self.assertEqual(_run_with_scale(1.0), _run_with_scale(500.0))

    def test_empty_approved_candidates_returns_clean_diagnostic(self) -> None:
        lexed = self.lexer.lex("ZA-YJV 4x25+1x16")
        flame_spec = self.flame.normalize(lexed)
        tree = self.syngraph.build_rewrite_tree(lexed, flame_spec)
        gate_res = self.gate.evaluate(flame_spec, [], total_area_mm2=116.0, has_known_gauge=True)
        scored = self.scorer.score(
            query_cores=lexed.cores,
            query_conductor=lexed.conductor_material,
            required_ampacity_a=115.0,
            rewrite_tree=tree,
            gate_result=gate_res,
            candidates=[],
        )
        self.assertEqual(scored.ranked_matches, ())
        self.assertIn("NO_APPROVED_CANDIDATES", scored.diagnostics)


if __name__ == "__main__":
    unittest.main()
