"""End-to-end integration tests for pipeline, CLI, and ThreadingHTTPServer API."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from cable_gauge_query import cli
from cable_gauge_query.cable_syngraph import SynonymRule
from cable_gauge_query.core.cable_store import CableGaugeError
from cable_gauge_query.pipeline import CableQueryPipeline
from cable_gauge_query.server import CableApiServer


class TestEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self._tmp.name)
        self.pipeline = CableQueryPipeline(state_dir=self.state_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_sample_procurement_demo_and_lineage(self) -> None:
        report = self.pipeline.run_demo()
        self.assertEqual(report["processed_queries"], 5)
        self.assertTrue(report["lineage_verification"]["valid"])
        self.assertEqual(report["lineage_verification"]["stale_cache_warnings"], [])
        first = report["results"][0]
        self.assertEqual(first["canonical_model"], "WDZA-YJY")
        self.assertEqual(first["top_sku"], "SKU-WDZA-YJY-4X25+1X16")
        self.assertGreaterEqual(first["blocked_slips"], 1)
        for row in report["results"]:
            self.assertIsNotNone(row["top_sku"])
        self.assertEqual(report["results"][-1]["top_sku"], "SKU-BTTZ-3X95+1X50")

    def test_degraded_demo_exercises_all_traps(self) -> None:
        report = self.pipeline.run_degraded_demo()
        by_id = {c["case_id"]: c for c in report["cases"]}
        self.assertTrue(by_id["EDGE-NFKC-OFFSET"]["spans_aligned"])
        self.assertEqual(by_id["EDGE-OOD-NOISE"]["gate_status"], "OOD_REJECTED")
        self.assertGreaterEqual(by_id["EDGE-DOWNGRADE-VV"]["blocked_slips"], 1)
        self.assertLess(by_id["EDGE-EXTREME-LOGITS"]["oracle_max_prob_err"], 1e-6)
        self.assertTrue(by_id["EDGE-SYNGRAPH-CYCLE"]["handled"])
        wal_case = by_id["EDGE-WAL-LOCK-OVERLAP-CACHE"]
        self.assertTrue(wal_case["optimistic_lock_blocked"])
        self.assertTrue(wal_case["window_overlap_blocked"])
        self.assertTrue(wal_case["cache_drift_blocked"])

    def test_dictionary_deploy_invalidates_downstream_cache_end_to_end(self) -> None:
        res1 = self.pipeline.rewrite_and_rank("WDZA-YJY 4x25+1x16", required_ampacity_a=115.0)
        res2 = self.pipeline.rewrite_and_rank("WDZA-YJY 4x25+1x16", required_ampacity_a=115.0)
        self.assertTrue(res2["rewrite_tree"]["cache_hit"])

        ver, _ = self.pipeline.deploy.current_state()
        new_rule = SynonymRule("WDZA", "WDZAN", 0.92, "fire_upgrade", 1).to_dict()
        receipt = self.pipeline.deploy_dictionary_edition(
            edition_id="ed-2027-e2e",
            expected_version=ver,
            effective_from="2026-09-01T00:00:00Z",
            effective_to="2027-09-01T00:00:00Z",
            rules=[new_rule],
            auto_close_previous=True,
        )
        self.assertEqual(receipt["edition"]["edition_id"], "ed-2027-e2e")
        res3 = self.pipeline.rewrite_and_rank("WDZA-YJY 4x25+1x16", required_ampacity_a=115.0)
        self.assertFalse(res3["rewrite_tree"]["cache_hit"])
        self.assertNotEqual(res1["cache_fingerprint"], res3["cache_fingerprint"])

    def test_http_api_routes_and_error_handling(self) -> None:
        server = CableApiServer(("127.0.0.1", 0), self.pipeline)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/routes", timeout=3) as resp:
                routes = json.loads(resp.read().decode("utf-8"))
                self.assertGreaterEqual(len(routes["routes"]), 10)

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/cable/query/rewrite",
                data=json.dumps({"query": "NH-YJV22 3x70+2x35", "required_ampacity_a": 210.0}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body["flame_spec"]["canonical_model"], "NH-YJV22")
                self.assertTrue(body["ampacity_ranking"]["ranked_matches"])

            bad_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/cable/lex",
                data=json.dumps({"query": "  "}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as http_err:
                urllib.request.urlopen(bad_req, timeout=3)
            self.assertEqual(http_err.exception.code, 422)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_cli_demo_and_degraded_exit_zero(self) -> None:
        self.assertEqual(cli.main(["demo"]), 0)
        self.assertEqual(cli.main(["degraded"]), 0)

    def test_cli_rewrite_invalid_returns_nonzero(self) -> None:
        self.assertEqual(cli.main(["rewrite", "--query", "   "]), 2)
        with self.assertRaises(CableGaugeError):
            self.pipeline.lexer.lex("")


if __name__ == "__main__":
    unittest.main()
