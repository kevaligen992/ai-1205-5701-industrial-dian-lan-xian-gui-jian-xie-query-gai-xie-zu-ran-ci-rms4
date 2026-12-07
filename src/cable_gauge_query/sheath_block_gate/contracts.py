"""Explicit data contracts for M4 (sheath_block_gate)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class CandidateSafetyProfile:
    """Safety & sheath specification of a candidate SKU or rewrite branch."""

    candidate_id: str
    model_code: str
    flame_tier: int
    fire_survival_min: int
    halogen_free: bool
    armored: bool
    raw_logit: float
    total_area_mm2: float
    known_insulation: bool = True


@dataclass(frozen=True)
class DowngradeBlockSlip:
    """Structured interception slip for blocked low-flame or OOD cable substitutions."""

    slip_id: str
    candidate_id: str
    requested_model: str
    candidate_model: str
    block_reason: str
    violations: tuple[str, ...]
    raw_confidence: float
    calibrated_confidence: float
    ood_energy: float
    feature_distance: float
    severity: str = "HARD_BLOCK"

    def to_dict(self) -> dict[str, Any]:
        return {
            "slip_id": self.slip_id,
            "candidate_id": self.candidate_id,
            "requested_model": self.requested_model,
            "candidate_model": self.candidate_model,
            "block_reason": self.block_reason,
            "violations": list(self.violations),
            "raw_confidence": round(self.raw_confidence, 6),
            "calibrated_confidence": round(self.calibrated_confidence, 6),
            "ood_energy": round(self.ood_energy, 6),
            "feature_distance": round(self.feature_distance, 6),
            "severity": self.severity,
        }


@dataclass(frozen=True)
class GateEvaluationResult:
    """Output of sheath_block_gate containing approved IDs and block slips."""

    edition_id: str
    config_hash: str
    gate_status: str
    ood_rejected: bool
    ood_energy: float
    feature_distance: float
    temperature: float
    approved_candidates: tuple[str, ...]
    calibrated_scores: dict[str, float]
    block_slips: tuple[DowngradeBlockSlip, ...]
    diagnostics: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "config_hash": self.config_hash,
            "gate_status": self.gate_status,
            "ood_rejected": self.ood_rejected,
            "ood_energy": round(self.ood_energy, 6),
            "feature_distance": round(self.feature_distance, 6),
            "temperature": round(self.temperature, 4),
            "approved_candidates": list(self.approved_candidates),
            "calibrated_scores": {k: round(v, 6) for k, v in self.calibrated_scores.items()},
            "block_slips": [s.to_dict() for s in self.block_slips],
            "diagnostics": list(self.diagnostics),
            "metadata": self.metadata,
        }
