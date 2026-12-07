"""Online-softmax stabilized scoring, high-precision Decimal oracle, and ampacity calibration."""

from __future__ import annotations

import decimal
import math
from typing import Sequence

from ..awg_gauge_lexer.contracts import CoreSpec
from ..cable_syngraph.contracts import RewriteTree
from ..core.cable_store import CalibrationError
from ..sheath_block_gate.contracts import GateEvaluationResult
from .contracts import AmpacityScoreResult, ScoredSkuMatch, SkuCandidate


def stable_logsumexp_and_probs(logits: Sequence[float]) -> tuple[float, list[float]]:
    """Compute online max-shifted logsumexp and softmax probabilities without overflow/underflow.

    Maintains running (m, l) state over a single pass so extreme logits like +/-500
    never trigger math.exp overflow or 0/0 NaN.
    """
    if not logits:
        raise CalibrationError("logits sequence cannot be empty")
    for val in logits:
        if not math.isfinite(val):
            raise CalibrationError(f"Non-finite logit encountered: {val}")

    running_max = float("-inf")
    running_sum = 0.0
    for x in logits:
        if x > running_max:
            if running_max == float("-inf"):
                running_sum = 1.0
            else:
                running_sum = running_sum * math.exp(running_max - x) + 1.0
            running_max = x
        else:
            running_sum += math.exp(x - running_max)

    lse = running_max + math.log(running_sum)
    probs = [math.exp(x - lse) for x in logits]
    return lse, probs


def decimal_softmax_oracle(logits: Sequence[float], prec: int = 50) -> tuple[float, list[float]]:
    """Arbitrary-precision Decimal reference oracle for numerical parity verification."""
    if not logits:
        raise CalibrationError("logits sequence cannot be empty")
    with decimal.localcontext() as ctx:
        ctx.prec = prec
        dec_logits = [decimal.Decimal(str(x)) for x in logits]
        max_x = max(dec_logits)
        exps = [(x - max_x).exp() for x in dec_logits]
        denom = sum(exps)
        lse = max_x + denom.ln()
        probs = [float(e / denom) for e in exps]
        return float(lse), probs


def compute_ampacity_fit(
    sku_ampacity_a: float,
    required_ampacity_a: float,
    *,
    deficit_penalty: float = 2.8,
    oversize_decay: float = 0.18,
) -> tuple[float, float, list[str]]:
    """Evaluate thermal current-carrying fit ratio I_sku / I_req."""
    if required_ampacity_a <= 0.0:
        return 1.0, 0.5, ["NO_AMPACITY_TARGET"]
    ratio = sku_ampacity_a / required_ampacity_a
    diag: list[str] = []
    if ratio < 1.0:
        score = -deficit_penalty * (1.0 - ratio)
        diag.append("AMPACITY_DEFICIT")
    elif ratio <= 1.35:
        score = 1.5 - abs(ratio - 1.12)
        diag.append("AMPACITY_OPTIMAL_MARGIN")
    else:
        score = max(0.1, 1.27 - oversize_decay * (ratio - 1.35))
        diag.append("AMPACITY_OVERSIZED")
    return round(ratio, 4), round(score, 6), diag


def compute_core_match_score(
    query_cores: Sequence[CoreSpec],
    sku_cores: Sequence[tuple[int, float]],
) -> float:
    """Measure normalized core-count and cross-section alignment in [0, 1]."""
    if not query_cores or not sku_cores:
        return 0.25
    q_map: dict[float, int] = {}
    for c in query_cores:
        q_map[c.area_mm2] = q_map.get(c.area_mm2, 0) + c.count
    s_map: dict[float, int] = {}
    for cnt, area in sku_cores:
        s_map[float(area)] = s_map.get(float(area), 0) + int(cnt)

    q_total = sum(cnt * area for area, cnt in q_map.items())
    s_total = sum(cnt * area for area, cnt in s_map.items())
    area_ratio = min(q_total, s_total) / max(q_total, s_total, 1e-6)

    common_keys = set(q_map) & set(s_map)
    exact_cores = sum(min(q_map[k], s_map[k]) for k in common_keys)
    total_cores = max(sum(q_map.values()), sum(s_map.values()), 1)
    core_overlap = exact_cores / total_cores
    return round(0.45 * area_ratio + 0.55 * core_overlap, 6)


def score_approved_skus(
    *,
    query_cores: Sequence[CoreSpec],
    query_conductor: str,
    required_ampacity_a: float,
    rewrite_tree: RewriteTree,
    gate_result: GateEvaluationResult,
    candidates: Sequence[SkuCandidate],
    edition_id: str,
    config_hash: str,
    rrf_k: int = 60,
    deficit_penalty: float = 2.8,
    oversize_decay: float = 0.18,
) -> AmpacityScoreResult:
    """Rank approved SKU candidates using scale-invariant RRF, ampacity fit, and online softmax."""
    approved_set = set(gate_result.approved_candidates)
    approved_skus = [c for c in candidates if c.sku_id in approved_set]

    if not approved_skus:
        return AmpacityScoreResult(
            edition_id=edition_id,
            config_hash=config_hash,
            logsumexp=0.0,
            required_ampacity_a=required_ampacity_a,
            ranked_matches=(),
            diagnostics=("NO_APPROVED_CANDIDATES",),
            metadata={"candidate_pool": len(candidates)},
        )

    branch_scores = {
        b.rewritten_model: b.length_normalized_score for b in rewrite_tree.branches
    }
    bm25_order = sorted(approved_skus, key=lambda s: (-s.bm25_raw, s.sku_id))
    bm25_rank = {s.sku_id: idx + 1 for idx, s in enumerate(bm25_order)}
    logit_order = sorted(
        approved_skus,
        key=lambda s: (-gate_result.calibrated_scores.get(s.sku_id, 0.5), s.sku_id),
    )
    logit_rank = {s.sku_id: idx + 1 for idx, s in enumerate(logit_order)}

    raw_composite_logits: list[float] = []
    per_sku_meta: list[tuple[SkuCandidate, float, float, float, float, str, list[str]]] = []

    for sku in approved_skus:
        amp_ratio, amp_score, amp_diag = compute_ampacity_fit(
            sku.ampacity_a,
            required_ampacity_a,
            deficit_penalty=deficit_penalty,
            oversize_decay=oversize_decay,
        )
        core_score = compute_core_match_score(query_cores, sku.cores)
        rrf = (1.0 / (rrf_k + bm25_rank[sku.sku_id])) + (1.0 / (rrf_k + logit_rank[sku.sku_id]))

        full_model = f"{sku.flame_code}-{sku.family}" if sku.flame_code != "NONE" else sku.family
        matched_branch = full_model if full_model in branch_scores else (
            rewrite_tree.branches[0].rewritten_model if rewrite_tree.branches else full_model
        )
        branch_bonus = 0.8 if full_model in branch_scores else 0.0
        cond_bonus = 0.6 if sku.conductor == query_conductor else -0.75
        if sku.conductor != query_conductor:
            amp_diag.append(f"CONDUCTOR_MISMATCH({query_conductor}!={sku.conductor})")

        cal_prob = gate_result.calibrated_scores.get(sku.sku_id, 0.5)
        composite = (
            1.4 * amp_score
            + 2.6 * core_score
            + 18.0 * rrf
            + 1.2 * cal_prob
            + branch_bonus
            + cond_bonus
        )
        raw_composite_logits.append(composite)
        per_sku_meta.append(
            (sku, composite, amp_ratio, amp_score, core_score, matched_branch, amp_diag)
        )

    lse, probs = stable_logsumexp_and_probs(raw_composite_logits)
    combined = [
        (meta, prob) for meta, prob in zip(per_sku_meta, probs)
    ]
    combined.sort(key=lambda item: (-item[0][1], item[0][0].sku_id))

    ranked: list[ScoredSkuMatch] = []
    for rank_idx, (meta, prob) in enumerate(combined, start=1):
        sku, composite, amp_ratio, amp_score, core_score, matched_branch, amp_diag = meta
        rrf_val = (1.0 / (rrf_k + bm25_rank[sku.sku_id])) + (1.0 / (rrf_k + logit_rank[sku.sku_id]))
        ranked.append(
            ScoredSkuMatch(
                sku_id=sku.sku_id,
                rank=rank_idx,
                final_score=composite,
                softmax_prob=prob,
                ampacity_ratio=amp_ratio,
                ampacity_score=amp_score,
                core_match_score=core_score,
                rrf_fusion_score=rrf_val,
                matched_branch=matched_branch,
                diagnostics=tuple(amp_diag),
            )
        )

    return AmpacityScoreResult(
        edition_id=edition_id,
        config_hash=config_hash,
        logsumexp=lse,
        required_ampacity_a=required_ampacity_a,
        ranked_matches=tuple(ranked),
        diagnostics=(),
        metadata={"approved_count": len(approved_skus)},
    )
