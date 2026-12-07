"""Unit tests for M6 cable_dict_deploy (includes  and )."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from cable_gauge_query.ampacity_match_scorer import AmpacityMatchScorerService
from cable_gauge_query.cable_dict_deploy import CableDictDeployService
from cable_gauge_query.cable_syngraph import SynonymGraphService, SynonymRule
from cable_gauge_query.cable_trace_journal import CableTraceJournalService
from cable_gauge_query.core.cable_store import EditionOverlapError, StaleVersionError
from cable_gauge_query.sheath_block_gate import SheathBlockGateService


class TestCableDictDeploy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self._tmp.name)
        self.syngraph = SynonymGraphService()
        self.gate = SheathBlockGateService()
        self.scorer = AmpacityMatchScorerService()
        self.journal = CableTraceJournalService(state_dir=self.state_dir)
        self.deploy = CableDictDeployService(
            state_dir=self.state_dir,
            syngraph=self.syngraph,
            gate=self.gate,
            scorer=self.scorer,
            journal=self.journal,
        )
        self.base_rules = [
            SynonymRule("ZC", "ZB", 0.85, "flame_upgrade", 1),
            SynonymRule("ZB", "ZA", 0.85, "flame_upgrade", 1),
        ]
        self.deploy.bootstrap_default_edition(self.base_rules)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_half_open_window_overlap_rejected_while_adjacent_allowed(self) -> None:
        """Overlapping [effective_from, effective_to) raises EditionOverlapError; adjacent [t1, t2) succeeds."""
        ver, _ = self.deploy.current_state()
        # Overlaps default [2026-01-01T00:00:00Z, 2026-12-31T00:00:00Z)
        with self.assertRaises(EditionOverlapError):
            self.deploy.deploy_edition(
                edition_id="ed-overlap",
                expected_version=ver,
                effective_from="2026-06-01T00:00:00Z",
                effective_to="2027-02-01T00:00:00Z",
                rules=self.base_rules,
            )

        # Adjacent starting at exact boundary 2026-12-31T00:00:00Z succeeds
        receipt = self.deploy.deploy_edition(
            edition_id="ed-adjacent-2027",
            expected_version=ver,
            effective_from="2026-12-31T00:00:00Z",
            effective_to="2027-12-31T00:00:00Z",
            rules=self.base_rules,
        )
        self.assertEqual(receipt.edition.edition_id, "ed-adjacent-2027")

    def test_optimistic_lock_rejects_stale_expected_version(self) -> None:
        """Stale concurrent submit with old expected_version is rejected under WAL BEGIN IMMEDIATE."""
        ver, _ = self.deploy.current_state()
        self.deploy.deploy_edition(
            edition_id="ed-2027-v2",
            expected_version=ver,
            effective_from="2026-06-01T00:00:00Z",
            effective_to="2027-06-01T00:00:00Z",
            rules=self.base_rules,
            auto_close_previous=True,
        )
        # Concurrent caller still holding old `ver` must be rejected
        with self.assertRaises(StaleVersionError) as ctx:
            self.deploy.deploy_edition(
                edition_id="ed-stale-race",
                expected_version=ver,
                effective_from="2027-06-01T00:00:00Z",
                effective_to="2028-01-01T00:00:00Z",
                rules=self.base_rules,
            )
        self.assertEqual(ctx.exception.code, "OPTIMISTIC_LOCK_CONFLICT")

    def test_wal_journal_mode_enabled_and_snapshot_written(self) -> None:
        self.assertEqual(self.deploy._store.db.journal_mode(), "wal")
        self.assertTrue((self.state_dir / "active_edition.json").is_file())

    def test_deploy_propagates_edition_and_hash_to_m3_m4_m5_m7(self) -> None:
        ver, _ = self.deploy.current_state()
        new_rules = self.base_rules + [SynonymRule("ZA", "WDZA", 0.91, "lszh_upgrade", 1)]
        receipt = self.deploy.deploy_edition(
            edition_id="ed-2027-q1",
            expected_version=ver,
            effective_from="2026-07-01T00:00:00Z",
            effective_to="2027-07-01T00:00:00Z",
            rules=new_rules,
            gate_overrides={"calibration_temperature": 1.6},
            scorer_overrides={"rrf_k": 50},
            auto_close_previous=True,
        )
        self.assertEqual(self.syngraph.edition_id, "ed-2027-q1")
        self.assertEqual(self.gate.edition_id, "ed-2027-q1")
        self.assertEqual(self.scorer.edition_id, "ed-2027-q1")
        self.assertEqual(self.syngraph.config_hash, receipt.edition.config_hash)
        self.assertEqual(self.gate.temperature, 1.6)
        self.assertEqual(self.scorer.rrf_k, 50)
        traces = self.journal.list_traces()
        self.assertTrue(any(t.event_type == "DICT_DEPLOY" and t.edition_id == "ed-2027-q1" for t in traces))

    def test_rollback_restores_previous_edition_and_propagates(self) -> None:
        ver1, ed1 = self.deploy.current_state()
        assert ed1 is not None
        receipt2 = self.deploy.deploy_edition(
            edition_id="ed-2027-bad",
            expected_version=ver1,
            effective_from="2026-08-01T00:00:00Z",
            effective_to="2027-08-01T00:00:00Z",
            rules=self.base_rules,
            auto_close_previous=True,
        )
        rb = self.deploy.rollback_edition(
            target_edition_id=ed1.edition_id,
            expected_version=receipt2.edition.ledger_version,
        )
        self.assertEqual(rb.action, "DICT_ROLLBACK")
        self.assertEqual(self.syngraph.edition_id, ed1.edition_id)
        self.assertEqual(self.gate.edition_id, ed1.edition_id)
        self.assertEqual(self.scorer.edition_id, ed1.edition_id)

    def test_invalid_window_order_rejected(self) -> None:
        ver, _ = self.deploy.current_state()
        with self.assertRaises(EditionOverlapError):
            self.deploy.deploy_edition(
                edition_id="ed-bad-window",
                expected_version=ver,
                effective_from="2027-06-01T00:00:00Z",
                effective_to="2027-01-01T00:00:00Z",
                rules=self.base_rules,
            )


if __name__ == "__main__":
    unittest.main()
