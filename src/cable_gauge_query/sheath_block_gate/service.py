"""Public service facade for M4 (sheath_block_gate)."""

from __future__ import annotations

from typing import Any, Sequence

from ..core.cable_store import compute_config_hash, load_defaults_config
from ..flame_grade_norm.contracts import FlameGradeSpec
from .contracts import CandidateSafetyProfile, GateEvaluationResult
from .jacket_guard import compute_ece, evaluate_sheath_gate, fit_temperature_scaler


class SheathBlockGateService:
    """Enforces flame/fire/LSZH/armor downgrade blocks and calibrated OOD rejection."""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        cfg = config or load_defaults_config()
        gate_cfg = cfg.get("gate", {})
        self.edition_id = str(cfg.get("default_edition_id", "ed-2026-q4-v1"))
        self.temperature = float(gate_cfg.get("calibration_temperature", 1.45))
        self.min_calibrated_confidence = float(gate_cfg.get("min_calibrated_confidence", 0.52))
        self.ood_energy_threshold = float(gate_cfg.get("ood_energy_threshold", 0.5))
        self.max_feature_distance = float(gate_cfg.get("max_feature_distance", 4.2))
        self.config_hash = compute_config_hash(
            {"edition_id": self.edition_id, "gate": gate_cfg}
        )
        self._cache: dict[str, GateEvaluationResult] = {}

    def sync_edition(
        self,
        edition_id: str,
        config_hash: str,
        gate_overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Update active edition metadata and clear stale calibration/gate cache."""
        if gate_overrides:
            if "calibration_temperature" in gate_overrides:
                self.temperature = float(gate_overrides["calibration_temperature"])
            if "min_calibrated_confidence" in gate_overrides:
                self.min_calibrated_confidence = float(gate_overrides["min_calibrated_confidence"])
            if "ood_energy_threshold" in gate_overrides:
                self.ood_energy_threshold = float(gate_overrides["ood_energy_threshold"])
        evicted = len(self._cache)
        self._cache.clear()
        self.edition_id = edition_id
        self.config_hash = config_hash
        return {
            "module": "sheath_block_gate",
            "active_edition": edition_id,
            "active_hash": config_hash,
            "evicted_entries": evicted,
        }

    def calibrate_temperature(self, logits: Sequence[float], labels: Sequence[int]) -> dict[str, float]:
        """Fit temperature scaler and verify ECE reduction."""
        fitted_t, ece_before, ece_after = fit_temperature_scaler(
            logits, labels, init_temp=self.temperature
        )
        self.temperature = fitted_t
        self._cache.clear()
        return {
            "temperature": fitted_t,
            "ece_before": ece_before,
            "ece_after": ece_after,
        }

    def evaluate(
        self,
        requested: FlameGradeSpec,
        candidates: Sequence[CandidateSafetyProfile],
        *,
        total_area_mm2: float,
        has_known_gauge: bool = True,
    ) -> GateEvaluationResult:
        """Evaluate candidate list against downgrade rules and OOD gate."""
        sig = "|".join(
            f"{c.candidate_id}:{c.raw_logit:.3f}:{c.flame_tier}:{c.fire_survival_min}"
            for c in candidates
        )
        key = f"{self.edition_id}|{self.config_hash}|{requested.canonical_model}|{total_area_mm2:.3f}|{has_known_gauge}|{sig}"
        if key in self._cache:
            return self._cache[key]

        result = evaluate_sheath_gate(
            requested,
            candidates,
            total_area_mm2=total_area_mm2,
            has_known_gauge=has_known_gauge,
            edition_id=self.edition_id,
            config_hash=self.config_hash,
            temperature=self.temperature,
            min_calibrated_confidence=self.min_calibrated_confidence,
            ood_energy_threshold=self.ood_energy_threshold,
            max_feature_distance=self.max_feature_distance,
        )
        self._cache[key] = result
        return result

    @staticmethod
    def measure_ece(probs: Sequence[float], labels: Sequence[int]) -> float:
        return compute_ece(probs, labels)
