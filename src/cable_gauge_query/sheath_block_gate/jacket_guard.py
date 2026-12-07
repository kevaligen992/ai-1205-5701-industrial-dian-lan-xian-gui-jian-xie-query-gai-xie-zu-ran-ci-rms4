"""Temperature-scaled calibration, energy/distance OOD guard, and downgrade blocker."""

from __future__ import annotations

import math
from typing import Sequence

from ..core.cable_store import CalibrationError
from ..flame_grade_norm.contracts import FlameGradeSpec
from .contracts import CandidateSafetyProfile, DowngradeBlockSlip, GateEvaluationResult

# Empirical in-distribution centroid over [log1p(area)/6, flame_tier/4, fire_min/180, lszh, armored]
_IN_DIST_CENTROID: tuple[float, float, float, float, float] = (0.58, 0.62, 0.22, 0.45, 0.35)
_FEATURE_SCALES: tuple[float, float, float, float, float] = (0.24, 0.32, 0.36, 0.49, 0.47)


def _sigmoid(x: float) -> float:
    if x >= 0.0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


def _logsumexp(values: Sequence[float]) -> float:
    if not values:
        raise CalibrationError("Cannot compute logsumexp on empty sequence")
    m = max(values)
    return m + math.log(sum(math.exp(v - m) for v in values))


def compute_ece(probs: Sequence[float], labels: Sequence[int], num_bins: int = 10) -> float:
    """Compute Expected Calibration Error across equal-width probability bins."""
    if len(probs) != len(labels) or not probs:
        raise CalibrationError("probs and labels must be non-empty and equal length")
    n = len(probs)
    ece = 0.0
    for b in range(num_bins):
        lo = b / num_bins
        hi = (b + 1) / num_bins
        indices = [
            i for i, p in enumerate(probs)
            if (lo <= p < hi) or (b == num_bins - 1 and p == 1.0)
        ]
        if not indices:
            continue
        avg_conf = sum(probs[i] for i in indices) / len(indices)
        avg_acc = sum(labels[i] for i in indices) / len(indices)
        ece += (len(indices) / n) * abs(avg_acc - avg_conf)
    return round(ece, 6)


def fit_temperature_scaler(
    logits: Sequence[float],
    labels: Sequence[int],
    *,
    init_temp: float = 1.0,
    lr: float = 0.15,
    steps: int = 160,
) -> tuple[float, float, float]:
    """Optimize positive temperature T minimizing binary NLL and return (T, ece_before, ece_after)."""
    if len(logits) != len(labels) or not logits:
        raise CalibrationError("Calibration logits and labels must be non-empty equal length")
    if init_temp <= 0.0:
        raise CalibrationError("Initial temperature must be > 0")

    raw_probs = [_sigmoid(z) for z in logits]
    ece_before = compute_ece(raw_probs, labels)

    log_t = math.log(init_temp)
    n = float(len(logits))
    for _ in range(steps):
        temp = math.exp(log_t)
        grad_log_t = 0.0
        for z, y in zip(logits, labels):
            scaled = z / temp
            p = _sigmoid(scaled)
            # d(NLL)/d(log_T) = (p - y) * (-z / T)
            grad_log_t += (p - float(y)) * (-scaled)
        log_t -= lr * (grad_log_t / n)
        log_t = max(math.log(0.25), min(math.log(8.0), log_t))

    fitted_t = round(math.exp(log_t), 6)
    cal_probs = [_sigmoid(z / fitted_t) for z in logits]
    ece_after = compute_ece(cal_probs, labels)
    return fitted_t, ece_before, ece_after


def compute_ood_energy_and_distance(
    *,
    total_area_mm2: float,
    flame: FlameGradeSpec,
    candidate_logits: Sequence[float],
    temperature: float,
    has_known_gauge: bool,
) -> tuple[float, float, list[str]]:
    """Compute energy score E(x) and standardized distance to detect OOD queries."""
    reasons: list[str] = []
    safe_area = max(total_area_mm2, 1e-6)
    feat = (
        math.log1p(safe_area) / 6.0,
        flame.flame_tier / 4.0,
        min(flame.fire_survival_min, 180) / 180.0,
        1.0 if flame.halogen_free else 0.0,
        1.0 if flame.armored else 0.0,
    )
    sq_dist = sum(
        ((f - c) / s) ** 2
        for f, c, s in zip(feat, _IN_DIST_CENTROID, _FEATURE_SCALES)
    )
    distance = math.sqrt(sq_dist)

    if not has_known_gauge or total_area_mm2 < 0.2 or total_area_mm2 > 2000.0:
        reasons.append("OUT_OF_RANGE_CONDUCTOR_AREA")
        distance += 2.5

    if "DEFAULT_INSULATION_YJV" in flame.diagnostics and flame.flame_tier == 0 and not has_known_gauge:
        reasons.append("UNKNOWN_CABLE_GRAMMAR")
        distance += 2.0

    logits = list(candidate_logits) if candidate_logits else [-2.5]
    scaled_logits = [z / max(temperature, 1e-4) for z in logits]
    energy = -temperature * _logsumexp(scaled_logits)
    return round(energy, 6), round(distance, 6), reasons


def check_safety_downgrade(
    requested: FlameGradeSpec,
    candidate: CandidateSafetyProfile,
) -> list[str]:
    """Detect any downward safety substitution on flame tier, fire survival, LSZH, or armor."""
    violations: list[str] = []
    if candidate.flame_tier < requested.flame_tier:
        violations.append(
            f"FLAME_TIER_DOWNGRADE({requested.flame_tier_label}:{requested.flame_tier}->tier:{candidate.flame_tier})"
        )
    if candidate.fire_survival_min < requested.fire_survival_min:
        violations.append(
            f"FIRE_SURVIVAL_DOWNGRADE({requested.fire_survival_min}m->{candidate.fire_survival_min}m)"
        )
    if requested.halogen_free and not candidate.halogen_free:
        violations.append("HALOGEN_FREE_LOST(WDZ->HALOGENATED)")
    if requested.armored and not candidate.armored:
        violations.append("ARMOR_PROTECTION_LOST(ARMORED->UNARMORED)")
    return violations


def evaluate_sheath_gate(
    requested: FlameGradeSpec,
    candidates: Sequence[CandidateSafetyProfile],
    *,
    total_area_mm2: float,
    has_known_gauge: bool,
    edition_id: str,
    config_hash: str,
    temperature: float = 1.45,
    min_calibrated_confidence: float = 0.52,
    ood_energy_threshold: float = 0.5,
    max_feature_distance: float = 4.2,
) -> GateEvaluationResult:
    """Evaluate safety downgrades and calibrated OOD rejection over candidate matches."""
    if temperature <= 0.0:
        raise CalibrationError("Temperature must be positive")

    logits = [c.raw_logit for c in candidates]
    energy, feat_dist, structural_reasons = compute_ood_energy_and_distance(
        total_area_mm2=total_area_mm2,
        flame=requested,
        candidate_logits=logits,
        temperature=temperature,
        has_known_gauge=has_known_gauge,
    )

    is_ood = (
        energy > ood_energy_threshold
        or feat_dist > max_feature_distance
        or bool(structural_reasons)
    )

    approved: list[str] = []
    calibrated_scores: dict[str, float] = {}
    slips: list[DowngradeBlockSlip] = []
    diagnostics: list[str] = list(structural_reasons)

    for idx, cand in enumerate(candidates, start=1):
        raw_conf = _sigmoid(cand.raw_logit)
        cal_conf = _sigmoid(cand.raw_logit / temperature)
        calibrated_scores[cand.candidate_id] = cal_conf

        violations = check_safety_downgrade(requested, cand)
        if is_ood:
            ood_reasons = tuple(structural_reasons or ["OOD_ENERGY_OR_DISTANCE_EXCEEDED"])
            slips.append(
                DowngradeBlockSlip(
                    slip_id=f"SLIP-{edition_id[-4:]}-{idx:03d}",
                    candidate_id=cand.candidate_id,
                    requested_model=requested.canonical_model,
                    candidate_model=cand.model_code,
                    block_reason="OOD_REJECTED",
                    violations=ood_reasons + tuple(violations),
                    raw_confidence=raw_conf,
                    calibrated_confidence=cal_conf,
                    ood_energy=energy,
                    feature_distance=feat_dist,
                    severity="OOD_BLOCK",
                )
            )
            continue

        if violations:
            slips.append(
                DowngradeBlockSlip(
                    slip_id=f"SLIP-{edition_id[-4:]}-{idx:03d}",
                    candidate_id=cand.candidate_id,
                    requested_model=requested.canonical_model,
                    candidate_model=cand.model_code,
                    block_reason="LOW_FLAME_DOWNGRADE_BLOCKED",
                    violations=tuple(violations),
                    raw_confidence=raw_conf,
                    calibrated_confidence=cal_conf,
                    ood_energy=energy,
                    feature_distance=feat_dist,
                    severity="HARD_BLOCK",
                )
            )
            continue

        if cal_conf < min_calibrated_confidence:
            slips.append(
                DowngradeBlockSlip(
                    slip_id=f"SLIP-{edition_id[-4:]}-{idx:03d}",
                    candidate_id=cand.candidate_id,
                    requested_model=requested.canonical_model,
                    candidate_model=cand.model_code,
                    block_reason="CALIBRATED_CONFIDENCE_BELOW_THRESHOLD",
                    violations=(f"CAL_CONF_{cal_conf:.3f}_LT_{min_calibrated_confidence:.3f}",),
                    raw_confidence=raw_conf,
                    calibrated_confidence=cal_conf,
                    ood_energy=energy,
                    feature_distance=feat_dist,
                    severity="SOFT_HOLD",
                )
            )
            continue

        approved.append(cand.candidate_id)

    if is_ood:
        gate_status = "OOD_REJECTED"
        diagnostics.append(f"OOD_REJECTED(energy={energy:.3f},dist={feat_dist:.3f})")
        if not candidates:
            slips.append(
                DowngradeBlockSlip(
                    slip_id=f"SLIP-{edition_id[-4:]}-000",
                    candidate_id="QUERY_GATE",
                    requested_model=requested.canonical_model,
                    candidate_model="NONE",
                    block_reason="OOD_REJECTED",
                    violations=tuple(structural_reasons or ["OOD_ENERGY_EXCEEDED"]),
                    raw_confidence=0.0,
                    calibrated_confidence=0.0,
                    ood_energy=energy,
                    feature_distance=feat_dist,
                    severity="OOD_BLOCK",
                )
            )
    elif approved:
        gate_status = "APPROVED_WITH_BLOCKS" if slips else "APPROVED"
    else:
        gate_status = "ALL_BLOCKED"

    return GateEvaluationResult(
        edition_id=edition_id,
        config_hash=config_hash,
        gate_status=gate_status,
        ood_rejected=is_ood,
        ood_energy=energy,
        feature_distance=feat_dist,
        temperature=temperature,
        approved_candidates=tuple(approved),
        calibrated_scores=calibrated_scores,
        block_slips=tuple(slips),
        diagnostics=tuple(diagnostics),
        metadata={"evaluated_count": len(candidates)},
    )
