"""Explicit data contracts for M6 (cable_dict_deploy)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class DictionaryEdition:
    """Versioned flame-retardant & synonym dictionary edition with half-open validity window."""

    edition_id: str
    ledger_version: int
    effective_from: str
    effective_to: str | None
    config_hash: str
    status: str
    rules_payload: list[dict[str, Any]]
    gate_overrides: dict[str, Any] = field(default_factory=dict)
    scorer_overrides: dict[str, Any] = field(default_factory=dict)
    created_utc: str = ""
    parent_edition_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "ledger_version": self.ledger_version,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "config_hash": self.config_hash,
            "status": self.status,
            "rule_count": len(self.rules_payload),
            "gate_overrides": self.gate_overrides,
            "scorer_overrides": self.scorer_overrides,
            "created_utc": self.created_utc,
            "parent_edition_id": self.parent_edition_id,
        }


@dataclass(frozen=True)
class DeployTransitionReceipt:
    """Receipt returned after atomic deploy/rollback and downstream cache invalidation."""

    action: str
    edition: DictionaryEdition
    previous_edition_id: str | None
    previous_version: int
    propagated_modules: tuple[dict[str, Any], ...]
    journal_trace_id: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "edition": self.edition.to_dict(),
            "previous_edition_id": self.previous_edition_id,
            "previous_version": self.previous_version,
            "propagated_modules": list(self.propagated_modules),
            "journal_trace_id": self.journal_trace_id,
        }
