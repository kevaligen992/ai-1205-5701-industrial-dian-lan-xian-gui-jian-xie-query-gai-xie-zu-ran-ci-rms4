"""Public service facade for M5 (ampacity_match_scorer)."""

from __future__ import annotations

from typing import Any, Sequence

from ..awg_gauge_lexer.contracts import CoreSpec
from ..cable_syngraph.contracts import RewriteTree
from ..core.cable_store import compute_config_hash, load_defaults_config
from ..sheath_block_gate.contracts import GateEvaluationResult
from .ampacity_calibrator import (
    decimal_softmax_oracle,
    score_approved_skus,
    stable_logsumexp_and_probs,
)
from .contracts import AmpacityScoreResult, SkuCandidate


class AmpacityMatchScorerService:
    """Calibrates thermal ampacity fit, RRF fusion, and stabilized softmax ranking."""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        cfg = config or load_defaults_config()
        scorer_cfg = cfg.get("scorer", {})
        self.edition_id = str(cfg.get("default_edition_id", "ed-2026-q4-v1"))
        self.rrf_k = int(scorer_cfg.get("rrf_k", 60))
        self.deficit_penalty = float(scorer_cfg.get("ampacity_deficit_penalty", 2.8))
        self.oversize_decay = float(scorer_cfg.get("ampacity_oversize_decay", 0.18))
        self.config_hash = compute_config_hash(
            {"edition_id": self.edition_id, "scorer": scorer_cfg}
        )
        self._cache: dict[str, AmpacityScoreResult] = {}

    def sync_edition(
        self,
        edition_id: str,
        config_hash: str,
        scorer_overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Update active edition metadata and evict stale scoring cache entries."""
        if scorer_overrides:
            if "rrf_k" in scorer_overrides:
                self.rrf_k = int(scorer_overrides["rrf_k"])
            if "ampacity_deficit_penalty" in scorer_overrides:
                self.deficit_penalty = float(scorer_overrides["ampacity_deficit_penalty"])
            if "ampacity_oversize_decay" in scorer_overrides:
                self.oversize_decay = float(scorer_overrides["ampacity_oversize_decay"])
        evicted = len(self._cache)
        self._cache.clear()
        self.edition_id = edition_id
        self.config_hash = config_hash
        return {
            "module": "ampacity_match_scorer",
            "active_edition": edition_id,
            "active_hash": config_hash,
            "evicted_entries": evicted,
        }

    def stable_softmax(self, logits: Sequence[float]) -> dict[str, Any]:
        """Expose  online softmax + Decimal oracle error check."""
        lse, probs = stable_logsumexp_and_probs(logits)
        return {"logsumexp": lse, "probs": probs}

    def oracle_compare(self, logits: Sequence[float]) -> dict[str, float]:
        """Compare fast online softmax against 50-digit Decimal oracle."""
        lse, probs = stable_logsumexp_and_probs(logits)
        ref_lse, ref_probs = decimal_softmax_oracle(logits)
        max_prob_err = max(abs(a - b) for a, b in zip(probs, ref_probs))
        return {
            "logsumexp_abs_err": abs(lse - ref_lse),
            "max_prob_abs_err": max_prob_err,
        }

    def score(
        self,
        *,
        query_cores: Sequence[CoreSpec],
        query_conductor: str,
        required_ampacity_a: float,
        rewrite_tree: RewriteTree,
        gate_result: GateEvaluationResult,
        candidates: Sequence[SkuCandidate],
    ) -> AmpacityScoreResult:
        """Score approved SKUs and cache by edition/config signature."""
        sku_sig = ",".join(sorted(gate_result.approved_candidates))
        cache_key = (
            f"{self.edition_id}|{self.config_hash}|{rewrite_tree.root_signature}|"
            f"{required_ampacity_a:.2f}|{sku_sig}"
        )
        if cache_key in self._cache:
            return self._cache[cache_key]

        result = score_approved_skus(
            query_cores=query_cores,
            query_conductor=query_conductor,
            required_ampacity_a=required_ampacity_a,
            rewrite_tree=rewrite_tree,
            gate_result=gate_result,
            candidates=candidates,
            edition_id=self.edition_id,
            config_hash=self.config_hash,
            rrf_k=self.rrf_k,
            deficit_penalty=self.deficit_penalty,
            oversize_decay=self.oversize_decay,
        )
        self._cache[cache_key] = result
        return result
