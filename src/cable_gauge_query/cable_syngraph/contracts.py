"""Explicit data contracts for M3 (cable_syngraph)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class SynonymRule:
    """Directed synonym / substitution edge in the cable rewrite DAG."""

    src: str
    dst: str
    weight: float
    relation: str = "equivalent"
    safety_delta: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "src": self.src,
            "dst": self.dst,
            "weight": self.weight,
            "relation": self.relation,
            "safety_delta": self.safety_delta,
        }


@dataclass(frozen=True)
class RewriteBranch:
    """Single candidate path in the canonicalized conductor-insulation rewrite tree."""

    branch_id: str
    rewritten_model: str
    core_signature: str
    canonical_query: str
    path_tokens: tuple[str, ...]
    raw_log_prob: float
    length_normalized_score: float
    safety_delta: int
    relation_chain: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "branch_id": self.branch_id,
            "rewritten_model": self.rewritten_model,
            "core_signature": self.core_signature,
            "canonical_query": self.canonical_query,
            "path_tokens": list(self.path_tokens),
            "raw_log_prob": round(self.raw_log_prob, 6),
            "length_normalized_score": round(self.length_normalized_score, 6),
            "safety_delta": self.safety_delta,
            "relation_chain": list(self.relation_chain),
        }


@dataclass(frozen=True)
class RewriteTree:
    """Canonicalized conductor-section-insulation rewrite tree emitted by cable_syngraph."""

    root_signature: str
    edition_id: str
    config_hash: str
    cache_key: str
    cache_hit: bool
    branches: tuple[RewriteBranch, ...]
    topological_order: tuple[str, ...]
    diagnostics: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "root_signature": self.root_signature,
            "edition_id": self.edition_id,
            "config_hash": self.config_hash,
            "cache_key": self.cache_key,
            "cache_hit": self.cache_hit,
            "topological_order": list(self.topological_order),
            "branches": [b.to_dict() for b in self.branches],
            "diagnostics": list(self.diagnostics),
            "metadata": self.metadata,
        }
