"""Public service facade for M3 (cable_syngraph) with edition-keyed cache invalidation."""

from __future__ import annotations

from typing import Any, Sequence

from ..awg_gauge_lexer.contracts import LexedCableQuery
from ..core.cable_store import CacheStaleError, compute_config_hash, load_defaults_config
from ..flame_grade_norm.contracts import FlameGradeSpec
from .contracts import RewriteTree, SynonymRule
from .synonym_dag import (
    DEFAULT_SYNONYM_RULES,
    detect_synonym_cycles,
    expand_rewrite_tree,
    format_core_signature,
    topological_sort_rules,
)


class SynonymGraphService:
    """Manages cycle-free cable synonym DAG expansion and edition-aware caching."""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        cfg = config or load_defaults_config()
        syn_cfg = cfg.get("syngraph", {})
        self.code_version = str(cfg.get("code_version", "cable-gauge-query/0.1.0"))
        self.edition_id = str(cfg.get("default_edition_id", "ed-2026-q4-v1"))
        self.beam_width = int(syn_cfg.get("beam_width", 6))
        self.length_alpha = float(syn_cfg.get("length_alpha", 0.65))
        self.ngram_block_size = int(syn_cfg.get("ngram_block_size", 2))
        self.max_expansion_depth = int(syn_cfg.get("max_expansion_depth", 4))
        self._rules: tuple[SynonymRule, ...] = DEFAULT_SYNONYM_RULES
        self.config_hash = compute_config_hash(
            {
                "edition_id": self.edition_id,
                "rules": [r.to_dict() for r in self._rules],
                "syngraph": syn_cfg,
            }
        )
        self._cache: dict[str, RewriteTree] = {}

    def sync_edition(
        self,
        edition_id: str,
        config_hash: str,
        rules: Sequence[SynonymRule] | None = None,
    ) -> dict[str, Any]:
        """Propagate newly deployed dictionary edition and purge stale cached trees."""
        if rules is not None:
            topological_sort_rules(rules)
            self._rules = tuple(rules)
        prev_edition = self.edition_id
        prev_hash = self.config_hash
        evicted = len(self._cache)
        self._cache.clear()
        self.edition_id = edition_id
        self.config_hash = config_hash
        return {
            "module": "cable_syngraph",
            "previous_edition": prev_edition,
            "previous_hash": prev_hash,
            "active_edition": edition_id,
            "active_hash": config_hash,
            "evicted_entries": evicted,
        }

    def validate_rules(self, rules: Sequence[SynonymRule]) -> dict[str, Any]:
        """Check whether candidate synonym rules form an acyclic DAG."""
        cycle = detect_synonym_cycles(rules)
        if cycle:
            return {"valid": False, "cycle_path": cycle}
        order = topological_sort_rules(rules)
        return {"valid": True, "cycle_path": [], "topological_order": list(order)}

    def verify_cache_signature(self, expected_edition_id: str, expected_config_hash: str) -> None:
        """Reject stale cached artifacts if edition or config hash drifted."""
        if expected_edition_id != self.edition_id or expected_config_hash != self.config_hash:
            raise CacheStaleError(
                "Cached rewrite tree invalidated due to edition/config drift",
                details={
                    "expected_edition_id": expected_edition_id,
                    "active_edition_id": self.edition_id,
                    "expected_config_hash": expected_config_hash,
                    "active_config_hash": self.config_hash,
                },
            )

    def build_rewrite_tree(
        self,
        lexed: LexedCableQuery,
        flame: FlameGradeSpec,
        *,
        rules_override: Sequence[SynonymRule] | None = None,
        expected_edition_id: str | None = None,
        expected_config_hash: str | None = None,
    ) -> RewriteTree:
        """Expand canonical rewrite tree using active DAG and edition cache."""
        if expected_edition_id is not None and expected_config_hash is not None:
            self.verify_cache_signature(expected_edition_id, expected_config_hash)

        active_rules = tuple(rules_override) if rules_override is not None else self._rules
        core_sig = format_core_signature(lexed.cores)
        lookup_key = f"{self.edition_id}|{self.config_hash}|{flame.canonical_model}:{core_sig}:{lexed.conductor_material}"

        if rules_override is None and lookup_key in self._cache:
            cached = self._cache[lookup_key]
            return RewriteTree(
                root_signature=cached.root_signature,
                edition_id=cached.edition_id,
                config_hash=cached.config_hash,
                cache_key=cached.cache_key,
                cache_hit=True,
                branches=cached.branches,
                topological_order=cached.topological_order,
                diagnostics=cached.diagnostics,
                metadata=cached.metadata,
            )

        tree = expand_rewrite_tree(
            lexed,
            flame,
            active_rules,
            edition_id=self.edition_id,
            config_hash=self.config_hash,
            code_version=self.code_version,
            beam_width=self.beam_width,
            length_alpha=self.length_alpha,
            ngram_block_size=self.ngram_block_size,
            max_depth=self.max_expansion_depth,
            cache_hit=False,
        )
        if rules_override is None:
            self._cache[lookup_key] = tree
        return tree
