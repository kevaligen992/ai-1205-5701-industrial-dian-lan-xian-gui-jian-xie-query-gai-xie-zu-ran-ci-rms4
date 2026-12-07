"""Unit tests for M3 cable_syngraph (includes )."""

from __future__ import annotations

import unittest

from cable_gauge_query.awg_gauge_lexer import AwgGaugeLexerService
from cable_gauge_query.cable_syngraph import SynonymGraphService, SynonymRule
from cable_gauge_query.core.cable_store import CacheStaleError, CycleDetectedError
from cable_gauge_query.flame_grade_norm import FlameGradeNormService


class TestCableSyngraph(unittest.TestCase):
    def setUp(self) -> None:
        self.lexer = AwgGaugeLexerService()
        self.flame = FlameGradeNormService()
        self.syngraph = SynonymGraphService()

    def test_cycle_detection_returns_explicit_cycle_path(self) -> None:
        """Cyclic synonym substitution rules must be rejected with CycleDetectedError and path."""
        cyclic = [
            SynonymRule("WDZA", "LSZH-A", 0.9),
            SynonymRule("LSZH-A", "ZA-LSZH", 0.9),
            SynonymRule("ZA-LSZH", "WDZA", 0.9),
        ]
        check = self.syngraph.validate_rules(cyclic)
        self.assertFalse(check["valid"])
        self.assertEqual(check["cycle_path"][0], check["cycle_path"][-1])
        self.assertIn("WDZA", check["cycle_path"])

        lexed = self.lexer.lex("WDZA-YJY 4x25+1x16")
        flame_spec = self.flame.normalize(lexed)
        with self.assertRaises(CycleDetectedError) as ctx:
            self.syngraph.build_rewrite_tree(lexed, flame_spec, rules_override=cyclic)
        self.assertEqual(ctx.exception.code, "SYNGRAPH_CYCLE_DETECTED")
        self.assertIn("cycle_path", ctx.exception.details)

    def test_rewrite_tree_canonicalizes_and_orders_branches(self) -> None:
        lexed = self.lexer.lex("ZR-YJV 3*16+1*10 B级阻燃")
        flame_spec = self.flame.normalize(lexed)
        tree = self.syngraph.build_rewrite_tree(lexed, flame_spec)
        self.assertGreater(len(tree.branches), 1)
        self.assertEqual(tree.branches[0].core_signature, "3x16+1x10")
        models = {b.rewritten_model for b in tree.branches}
        self.assertIn("ZB-YJV", models)
        self.assertIn("WDZB-YJV", models)

    def test_beam_search_length_normalization_and_no_empty_models(self) -> None:
        lexed = self.lexer.lex("NH-YJV22 3x70+2x35")
        flame_spec = self.flame.normalize(lexed)
        tree = self.syngraph.build_rewrite_tree(lexed, flame_spec)
        scores = [b.length_normalized_score for b in tree.branches]
        self.assertEqual(scores, sorted(scores, reverse=True))
        for br in tree.branches:
            self.assertTrue(br.rewritten_model)
            self.assertTrue(br.canonical_query)

    def test_cache_hit_and_edition_sync_invalidation(self) -> None:
        lexed = self.lexer.lex("WDZA-YJY 4x25+1x16")
        flame_spec = self.flame.normalize(lexed)
        first = self.syngraph.build_rewrite_tree(lexed, flame_spec)
        self.assertFalse(first.cache_hit)

        second = self.syngraph.build_rewrite_tree(lexed, flame_spec)
        self.assertTrue(second.cache_hit)
        self.assertEqual(first.cache_key, second.cache_key)

        evict_info = self.syngraph.sync_edition("ed-2027-q1", "newhash12345678")
        self.assertGreaterEqual(evict_info["evicted_entries"], 1)
        third = self.syngraph.build_rewrite_tree(lexed, flame_spec)
        self.assertFalse(third.cache_hit)
        self.assertNotEqual(first.cache_key, third.cache_key)

    def test_verify_cache_signature_rejects_drifted_config(self) -> None:
        with self.assertRaises(CacheStaleError):
            self.syngraph.verify_cache_signature(self.syngraph.edition_id, "drifted-hash")

    def test_topological_order_is_deterministic_for_valid_dag(self) -> None:
        rules = [
            SynonymRule("ZC", "ZB", 0.85),
            SynonymRule("ZB", "ZA", 0.85),
            SynonymRule("ZA", "WDZA", 0.90),
        ]
        res = self.syngraph.validate_rules(rules)
        self.assertTrue(res["valid"])
        order = res["topological_order"]
        self.assertLess(order.index("ZC"), order.index("ZB"))
        self.assertLess(order.index("ZB"), order.index("ZA"))
        self.assertLess(order.index("ZA"), order.index("WDZA"))


if __name__ == "__main__":
    unittest.main()
