"""Explicit data contracts for M5 (ampacity_match_scorer)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class SkuCandidate:
    """Catalog cable SKU candidate evaluated for ampacity and rewrite match."""

    sku_id: str
    family: str
    flame_code: str
    flame_tier: int
    fire_survival_min: int
    halogen_free: bool
    armored: bool
    conductor: str
    cores: tuple[tuple[int, float], ...]
    voltage_kv: str
    ampacity_a: float
    base_logit: float
    bm25_raw: float


@dataclass(frozen=True)
class ScoredSkuMatch:
    """Ranked SKU entry with stabilized softmax probability and ampacity breakdown."""

    sku_id: str
    rank: int
    final_score: float
    softmax_prob: float
    ampacity_ratio: float
    ampacity_score: float
    core_match_score: float
    rrf_fusion_score: float
    matched_branch: str
    diagnostics: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "rank": self.rank,
            "final_score": round(self.final_score, 6),
            "softmax_prob": round(self.softmax_prob, 6),
            "ampacity_ratio": round(self.ampacity_ratio, 4),
            "ampacity_score": round(self.ampacity_score, 6),
            "core_match_score": round(self.core_match_score, 6),
            "rrf_fusion_score": round(self.rrf_fusion_score, 6),
            "matched_branch": self.matched_branch,
            "diagnostics": list(self.diagnostics),
        }


@dataclass(frozen=True)
class AmpacityScoreResult:
    """Complete scoring output returned by ampacity_match_scorer."""

    edition_id: str
    config_hash: str
    logsumexp: float
    required_ampacity_a: float
    ranked_matches: tuple[ScoredSkuMatch, ...]
    diagnostics: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "config_hash": self.config_hash,
            "logsumexp": round(self.logsumexp, 6),
            "required_ampacity_a": self.required_ampacity_a,
            "ranked_matches": [m.to_dict() for m in self.ranked_matches],
            "diagnostics": list(self.diagnostics),
            "metadata": self.metadata,
        }
