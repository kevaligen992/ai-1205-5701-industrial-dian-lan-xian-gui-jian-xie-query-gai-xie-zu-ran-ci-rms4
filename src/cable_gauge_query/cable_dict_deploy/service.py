"""Public service facade for M6 (cable_dict_deploy) with cross-module propagation."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

from ..ampacity_match_scorer.service import AmpacityMatchScorerService
from ..cable_syngraph.contracts import SynonymRule
from ..cable_syngraph.service import SynonymGraphService
from ..cable_trace_journal.service import CableTraceJournalService
from ..core.cable_store import load_defaults_config, resolve_state_dir
from ..sheath_block_gate.service import SheathBlockGateService
from .contracts import DeployTransitionReceipt, DictionaryEdition
from .edition_ledger import EditionLedgerStore


class CableDictDeployService:
    """Deploys/rolls back dictionary editions and propagates invalidation across M3/M4/M5/M7."""

    def __init__(
        self,
        *,
        state_dir: Path | str | None = None,
        syngraph: SynonymGraphService | None = None,
        gate: SheathBlockGateService | None = None,
        scorer: AmpacityMatchScorerService | None = None,
        journal: CableTraceJournalService | None = None,
        config: dict[str, Any] | None = None,
    ) -> None:
        self.state_dir = resolve_state_dir(state_dir)
        self.config = config or load_defaults_config()
        self._store = EditionLedgerStore(self.state_dir)
        self.syngraph = syngraph
        self.gate = gate
        self.scorer = scorer
        self.journal = journal

    def bootstrap_default_edition(self, default_rules: Sequence[SynonymRule]) -> DictionaryEdition:
        """Seed initial active edition if ledger is empty."""
        ver, active = self._store.get_state()
        if active is not None:
            self._propagate(active, action="DICT_SYNC", trace_id=None)
            return active
        rules_payload = [r.to_dict() for r in default_rules]
        edition_id = str(self.config.get("default_edition_id", "ed-2026-q4-v1"))
        edition, _, _ = self._store.commit_edition(
            edition_id=edition_id,
            expected_version=ver,
            effective_from="2026-01-01T00:00:00Z",
            effective_to="2026-12-31T00:00:00Z",
            rules_payload=rules_payload,
            gate_overrides=self.config.get("gate", {}),
            scorer_overrides=self.config.get("scorer", {}),
        )
        self._propagate(edition, action="DICT_DEPLOY", trace_id=f"TRACE-BOOT-{edition.ledger_version}")
        return edition

    def current_state(self) -> tuple[int, DictionaryEdition | None]:
        return self._store.get_state()

    def list_editions(self) -> list[DictionaryEdition]:
        return self._store.list_editions()

    def _propagate(
        self,
        edition: DictionaryEdition,
        *,
        action: str,
        trace_id: str | None,
    ) -> tuple[dict[str, Any], ...]:
        propagated: list[dict[str, Any]] = []
        rule_objs = [SynonymRule(**r) for r in edition.rules_payload]
        if self.syngraph is not None:
            propagated.append(
                self.syngraph.sync_edition(edition.edition_id, edition.config_hash, rule_objs)
            )
        if self.gate is not None:
            propagated.append(
                self.gate.sync_edition(
                    edition.edition_id, edition.config_hash, edition.gate_overrides
                )
            )
        if self.scorer is not None:
            propagated.append(
                self.scorer.sync_edition(
                    edition.edition_id, edition.config_hash, edition.scorer_overrides
                )
            )
        if self.journal is not None and trace_id is not None:
            digest, _ = self.journal.build_fingerprint(
                edition_id=edition.edition_id,
                config_hash=edition.config_hash,
                upstream_payload=edition.rules_payload,
            )
            self.journal.record_event(
                trace_id=trace_id,
                event_type=action,
                edition_id=edition.edition_id,
                config_hash=edition.config_hash,
                upstream_digest=digest,
                summary={
                    "ledger_version": edition.ledger_version,
                    "propagated_modules": [p["module"] for p in propagated],
                },
            )
        return tuple(propagated)

    def deploy_edition(
        self,
        *,
        edition_id: str,
        expected_version: int,
        effective_from: str,
        effective_to: str | None,
        rules: Sequence[SynonymRule],
        gate_overrides: dict[str, Any] | None = None,
        scorer_overrides: dict[str, Any] | None = None,
        auto_close_previous: bool = False,
    ) -> DeployTransitionReceipt:
        """Validate rules DAG, commit edition under WAL optimistic lock, and invalidate caches."""
        if self.syngraph is not None:
            check = self.syngraph.validate_rules(rules)
            if not check["valid"]:
                # Delegate cycle error creation via sync_edition/topological check
                self.syngraph.sync_edition(edition_id, "pending", rules)

        edition, prev_id, prev_ver = self._store.commit_edition(
            edition_id=edition_id,
            expected_version=expected_version,
            effective_from=effective_from,
            effective_to=effective_to,
            rules_payload=[r.to_dict() for r in rules],
            gate_overrides=gate_overrides,
            scorer_overrides=scorer_overrides,
            auto_close_previous=auto_close_previous,
        )
        trace_id = f"TRACE-DEPLOY-{edition.edition_id}-v{edition.ledger_version}"
        propagated = self._propagate(edition, action="DICT_DEPLOY", trace_id=trace_id)
        return DeployTransitionReceipt(
            action="DICT_DEPLOY",
            edition=edition,
            previous_edition_id=prev_id,
            previous_version=prev_ver,
            propagated_modules=propagated,
            journal_trace_id=trace_id if self.journal is not None else None,
        )

    def rollback_edition(
        self,
        *,
        target_edition_id: str,
        expected_version: int,
    ) -> DeployTransitionReceipt:
        """Atomically roll back to a prior edition and propagate cache invalidation."""
        edition, prev_id, prev_ver = self._store.rollback_to_edition(
            target_edition_id=target_edition_id,
            expected_version=expected_version,
        )
        trace_id = f"TRACE-ROLLBACK-{edition.edition_id}-v{edition.ledger_version}"
        propagated = self._propagate(edition, action="DICT_ROLLBACK", trace_id=trace_id)
        return DeployTransitionReceipt(
            action="DICT_ROLLBACK",
            edition=edition,
            previous_edition_id=prev_id,
            previous_version=prev_ver,
            propagated_modules=propagated,
            journal_trace_id=trace_id if self.journal is not None else None,
        )
