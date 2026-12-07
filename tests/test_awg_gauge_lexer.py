"""Unit tests for M1 awg_gauge_lexer (includes )."""

from __future__ import annotations

import unicodedata
import unittest

from cable_gauge_query.awg_gauge_lexer import AwgGaugeLexerService
from cable_gauge_query.core.cable_store import LexerError


class TestAwgGaugeLexer(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = AwgGaugeLexerService()

    def test_nfkc_fullwidth_combining_emoji_offsets(self) -> None:
        """NFKC folding, superscripts, combining marks, and emoji preserve exact raw [start, end) spans."""
        raw = "急采⚡ ３×１６＋１×１０mm²  AWG#４/０ ＺＡ－ＹＪＶ\u0301 e\u0301 0.6/1kV"
        lexed = self.svc.lex(raw)
        self.assertGreaterEqual(len(lexed.tokens), 4)
        for tok in lexed.tokens:
            self.assertEqual(raw[tok.span.start : tok.span.end], tok.surface)

        # Anti-naive check: naive NFKC string offsets drift vs raw string length
        naive_norm = unicodedata.normalize("NFKC", raw)
        self.assertNotEqual(len(naive_norm), len(raw))
        bundle_tok = next(t for t in lexed.tokens if t.kind == "CORE_BUNDLE")
        self.assertEqual(bundle_tok.normalized, "3x16+1x10")
        self.assertEqual(raw[bundle_tok.span.start : bundle_tok.span.end], "３×１６＋１×１０mm²")

    def test_awg_slash_zero_conversion_and_iec_snap(self) -> None:
        res_4_0 = self.svc.convert_awg("4/0")
        self.assertAlmostEqual(float(res_4_0["exact_mm2"]), 107.22, delta=0.2)
        self.assertEqual(res_4_0["snapped_mm2"], 95.0)

        res_2_0 = self.svc.convert_awg("2/0")
        self.assertAlmostEqual(float(res_2_0["exact_mm2"]), 67.43, delta=0.2)
        self.assertEqual(res_2_0["snapped_mm2"], 70.0)

    def test_mixed_awg_bundle_lexing(self) -> None:
        lexed = self.svc.lex("3xAWG2/0+2xAWG2 NH YJV22 铠装")
        self.assertEqual(len(lexed.cores), 2)
        self.assertEqual(lexed.cores[0].count, 3)
        self.assertEqual(lexed.cores[0].area_mm2, 70.0)
        self.assertEqual(lexed.cores[0].source_unit, "AWG")
        self.assertEqual(lexed.cores[1].count, 2)
        self.assertEqual(lexed.cores[1].area_mm2, 35.0)
        self.assertAlmostEqual(lexed.total_copper_area_mm2, 3 * 70.0 + 2 * 35.0, places=3)

    def test_split_core_chinese_shorthand_infers_neutral(self) -> None:
        lexed = self.svc.lex("ZA-YJV 3+1芯 50mm² 0.6/1kV")
        self.assertEqual(len(lexed.cores), 2)
        self.assertEqual(lexed.cores[0].count, 3)
        self.assertEqual(lexed.cores[0].area_mm2, 50.0)
        self.assertEqual(lexed.cores[1].count, 1)
        self.assertEqual(lexed.cores[1].area_mm2, 25.0)
        self.assertEqual(lexed.voltage_kv, "0.6/1kV")

    def test_aluminum_conductor_detection(self) -> None:
        lexed = self.svc.lex("ZC-YJLV 4x35+1x16 铝芯电缆")
        self.assertEqual(lexed.conductor_material, "Al")
        self.assertAlmostEqual(lexed.total_copper_area_mm2, 156.0, places=3)

    def test_empty_and_invalid_awg_raise_lexer_error(self) -> None:
        with self.assertRaises(LexerError):
            self.svc.lex("   ")
        with self.assertRaises(LexerError):
            self.svc.convert_awg("AWG99")


if __name__ == "__main__":
    unittest.main()
