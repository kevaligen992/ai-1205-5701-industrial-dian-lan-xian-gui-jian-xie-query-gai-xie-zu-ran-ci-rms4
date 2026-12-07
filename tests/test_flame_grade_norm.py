"""Unit tests for M2 flame_grade_norm (includes )."""

from __future__ import annotations

import unittest

from cable_gauge_query.awg_gauge_lexer import AwgGaugeLexerService
from cable_gauge_query.flame_grade_norm import FlameGradeNormService


class TestFlameGradeNorm(unittest.TestCase):
    def setUp(self) -> None:
        self.lexer = AwgGaugeLexerService()
        self.norm = FlameGradeNormService()

    def test_viterbi_blocks_illegal_bio_transitions(self) -> None:
        """Greedy decoding allows O -> I-FLAME or cross-entity I-tags; Viterbi enforces legal BIO."""
        lexed = self.lexer.lex("阻燃 阻燃 低烟无卤 阻燃 ZA YJV 3x50+1x25 22")
        # Construct adversarial emission overrides where naive argmax emits O -> I-FLAME -> I-INSUL
        adversarial = []
        for idx, _ in enumerate(lexed.tokens):
            if idx == 0:
                adversarial.append({"O": 5.0, "B-FLAME": 1.0})
            elif idx == 1:
                adversarial.append({"I-FLAME": 6.0, "B-FLAME": 4.2, "O": 0.5})
            elif idx == 2:
                adversarial.append({"I-INSUL": 6.0, "B-INSUL": 4.0, "O": 0.5})
            else:
                adversarial.append({"O": 3.0})

        spec = self.norm.normalize(lexed, raw_emissions_override=adversarial)
        decoded_tags = [t.tag for t in spec.bio_sequence]
        check = self.norm.validate_bio_sequence(decoded_tags)
        self.assertTrue(check["valid"])
        self.assertEqual(check["illegal_transitions"], 0)
        self.assertGreaterEqual(spec.illegal_transitions_blocked, 2)

    def test_lszh_flame_a_upgrades_yjv_to_yjy(self) -> None:
        lexed = self.lexer.lex("低烟无卤 A级阻燃 YJV 4x25+1x16 铜芯")
        spec = self.norm.normalize(lexed)
        self.assertEqual(spec.canonical_prefix, "WDZA")
        self.assertEqual(spec.canonical_family, "YJY")
        self.assertEqual(spec.canonical_model, "WDZA-YJY")
        self.assertEqual(spec.flame_tier, 4)
        self.assertTrue(spec.halogen_free)

    def test_fire_survival_armored_mapping(self) -> None:
        lexed = self.lexer.lex("3xAWG2/0+2xAWG2 NH YJV22 铠装耐火电缆")
        spec = self.norm.normalize(lexed)
        self.assertEqual(spec.canonical_prefix, "NH")
        self.assertEqual(spec.fire_survival_min, 90)
        self.assertTrue(spec.armored)
        self.assertEqual(spec.armor_code, "22")
        self.assertEqual(spec.canonical_model, "NH-YJV22")

    def test_mineral_insulated_bttz_defaults_highest_fire_tier(self) -> None:
        lexed = self.lexer.lex("矿物质绝缘 BTTZ 3x95+1x50")
        spec = self.norm.normalize(lexed)
        self.assertEqual(spec.canonical_family, "BTTZ")
        self.assertEqual(spec.fire_survival_min, 180)
        self.assertEqual(spec.flame_tier, 4)
        self.assertTrue(spec.halogen_free)
        self.assertTrue(spec.armored)

    def test_ul_plenum_cmp_and_lszh_mapping(self) -> None:
        lexed = self.lexer.lex("CMP LSZH KVV 7x2.5")
        spec = self.norm.normalize(lexed)
        self.assertEqual(spec.flame_tier, 4)
        self.assertTrue(spec.halogen_free)
        self.assertEqual(spec.canonical_prefix, "WDZA")

    def test_bio_validator_detects_illegal_sequence(self) -> None:
        bad = self.norm.validate_bio_sequence(["I-FLAME", "B-INSUL", "I-ARMOR"])
        self.assertFalse(bad["valid"])
        self.assertEqual(bad["illegal_transitions"], 2)


if __name__ == "__main__":
    unittest.main()
