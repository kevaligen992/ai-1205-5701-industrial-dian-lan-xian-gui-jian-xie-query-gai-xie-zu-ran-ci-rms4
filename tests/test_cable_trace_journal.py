"""Unit tests for M7 cable_trace_journal (includes )."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from cable_gauge_query.cable_trace_journal import CableTraceJournalService
from cable_gauge_query.core.cable_store import CacheStaleError


class TestCableTraceJournal(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self._tmp.name)
        self.journal = CableTraceJournalService(state_dir=self.state_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cache_fingerprint_invalidates_on_config_or_edition_change(self) -> None:
        """Changing edition_id or upstream rules shifts cache fingerprint and rejects stale artifacts."""
        d1, fp1 = self.journal.build_fingerprint(
            edition_id="ed-v1",
            config_hash="hash_aaa",
            upstream_payload={"alpha": 0.65},
        )
        _, fp2 = self.journal.build_fingerprint(
            edition_id="ed-v1",
            config_hash="hash_bbb",
            upstream_payload={"alpha": 0.75},
        )
        self.assertNotEqual(fp1, fp2)
        with self.assertRaises(CacheStaleError) as ctx:
            self.journal.assert_fresh(expected_fingerprint=fp1, actual_fingerprint=fp2)
        self.assertEqual(ctx.exception.code, "CACHE_SIGNATURE_STALE")

        self.journal.record_event(
            trace_id="T-1",
            event_type="DICT_DEPLOY",
            edition_id="ed-v2",
            config_hash="hash_bbb",
            upstream_digest=d1,
            summary={"action": "deploy"},
        )
        self.journal.record_event(
            trace_id="T-2",
            event_type="QUERY_REWRITE",
            edition_id="ed-v1",
            config_hash="hash_aaa",
            upstream_digest=d1,
            summary={"query": "stale"},
        )
        report = self.journal.verify_lineage()
        self.assertGreaterEqual(len(report.stale_cache_warnings), 1)

    def test_hash_chain_continuity_across_multiple_events(self) -> None:
        d, _ = self.journal.build_fingerprint(
            edition_id="ed-1",
            config_hash="cfg-1",
            upstream_payload={"k": 1},
        )
        r1 = self.journal.record_event(
            trace_id="TR-001",
            event_type="DICT_DEPLOY",
            edition_id="ed-1",
            config_hash="cfg-1",
            upstream_digest=d,
            summary={"step": 1},
        )
        r2 = self.journal.record_event(
            trace_id="TR-002",
            event_type="QUERY_REWRITE",
            edition_id="ed-1",
            config_hash="cfg-1",
            upstream_digest=d,
            summary={"step": 2},
        )
        self.assertEqual(r2.prev_entry_hash, r1.entry_hash)
        report = self.journal.verify_lineage()
        self.assertTrue(report.valid)
        self.assertEqual(report.total_records, 2)
        self.assertEqual(report.stale_cache_warnings, ())

    def test_tampered_sqlite_row_detected_by_verify_lineage(self) -> None:
        d, _ = self.journal.build_fingerprint(
            edition_id="ed-1",
            config_hash="cfg-1",
            upstream_payload={"k": 1},
        )
        self.journal.record_event(
            trace_id="TR-TAMPER",
            event_type="QUERY_REWRITE",
            edition_id="ed-1",
            config_hash="cfg-1",
            upstream_digest=d,
            summary={"top_sku": "SKU-A"},
        )
        with self.journal._store.db.begin_immediate() as conn:
            conn.execute("UPDATE cable_traces SET summary_json = '{\"top_sku\":\"SKU-TAMPERED\"}' WHERE seq_no = 1")
        report = self.journal.verify_lineage()
        self.assertFalse(report.valid)
        self.assertTrue(any("entry_hash_tampered" in b for b in report.broken_links))

    def test_wal_mode_and_atomic_manifest_created(self) -> None:
        self.assertEqual(self.journal._store.db.journal_mode(), "wal")
        d, _ = self.journal.build_fingerprint(
            edition_id="ed-1",
            config_hash="cfg-1",
            upstream_payload={},
        )
        self.journal.record_event(
            trace_id="TR-M",
            event_type="DICT_DEPLOY",
            edition_id="ed-1",
            config_hash="cfg-1",
            upstream_digest=d,
            summary={},
        )
        self.assertTrue((self.state_dir / "journal_manifest.json").is_file())

    def test_list_traces_respects_limit_and_order(self) -> None:
        d, _ = self.journal.build_fingerprint(
            edition_id="ed-1",
            config_hash="cfg-1",
            upstream_payload={},
        )
        for i in range(5):
            self.journal.record_event(
                trace_id=f"TR-{i}",
                event_type="QUERY_REWRITE",
                edition_id="ed-1",
                config_hash="cfg-1",
                upstream_digest=d,
                summary={"i": i},
            )
        rows = self.journal.list_traces(limit=3)
        self.assertEqual([r.trace_id for r in rows], ["TR-0", "TR-1", "TR-2"])

    def test_empty_journal_verifies_cleanly(self) -> None:
        report = self.journal.verify_lineage()
        self.assertTrue(report.valid)
        self.assertEqual(report.total_records, 0)


if __name__ == "__main__":
    unittest.main()
