"""Cycle-checked synonym DAG expansion with length-normalized beam search."""

from __future__ import annotations

import hashlib
import math
from typing import Iterable, Sequence

from ..awg_gauge_lexer.contracts import CoreSpec, LexedCableQuery
from ..core.cable_store import CycleDetectedError
from ..flame_grade_norm.contracts import FlameGradeSpec
from .contracts import RewriteBranch, RewriteTree, SynonymRule

DEFAULT_SYNONYM_RULES: tuple[SynonymRule, ...] = (
    SynonymRule("WDZA", "WDZAN", 0.78, relation="fire_upgrade", safety_delta=1),
    SynonymRule("WDZB", "WDZA", 0.84, relation="flame_upgrade", safety_delta=1),
    SynonymRule("WDZC", "WDZB", 0.82, relation="flame_upgrade", safety_delta=1),
    SynonymRule("ZA", "WDZA", 0.90, relation="lszh_upgrade", safety_delta=1),
    SynonymRule("ZB", "ZA", 0.85, relation="flame_upgrade", safety_delta=1),
    SynonymRule("ZB", "WDZB", 0.88, relation="lszh_upgrade", safety_delta=1),
    SynonymRule("ZC", "ZB", 0.86, relation="flame_upgrade", safety_delta=1),
    SynonymRule("ZC", "WDZC", 0.84, relation="lszh_upgrade", safety_delta=1),
    SynonymRule("ZC", "NONE", 0.55, relation="flame_downgrade", safety_delta=-2),
    SynonymRule("ZA", "NONE", 0.45, relation="flame_downgrade", safety_delta=-4),
    SynonymRule("NH", "WDZBN", 0.86, relation="lszh_upgrade", safety_delta=1),
    SynonymRule("NH", "WDZAN", 0.80, relation="flame_fire_upgrade", safety_delta=2),
    SynonymRule("YJV", "YJY", 0.87, relation="insulation_lszh", safety_delta=1),
    SynonymRule("YJV", "VV", 0.58, relation="insulation_downgrade", safety_delta=-2),
    SynonymRule("YJV22", "YJY23", 0.89, relation="armor_lszh", safety_delta=1),
    SynonymRule("KVV22", "KYJY23", 0.84, relation="control_lszh", safety_delta=1),
    SynonymRule("BYJ", "BV", 0.52, relation="insulation_downgrade", safety_delta=-1),
    SynonymRule("BTTZ", "WDZAN", 0.72, relation="mineral_equiv", safety_delta=0),
)


def detect_synonym_cycles(rules: Sequence[SynonymRule]) -> list[str]:
    """Validate synonym graph is a strict DAG via 3-color DFS."""
    adjacency: dict[str, list[str]] = {}
    nodes: set[str] = set()
    for rule in rules:
        adjacency.setdefault(rule.src, []).append(rule.dst)
        nodes.add(rule.src)
        nodes.add(rule.dst)

    state: dict[str, int] = {}
    stack: list[str] = []

    def dfs(node: str) -> list[str] | None:
        state[node] = 1
        stack.append(node)
        for nxt in sorted(adjacency.get(node, ())):
            nxt_state = state.get(nxt, 0)
            if nxt_state == 1:
                idx = stack.index(nxt)
                return stack[idx:] + [nxt]
            if nxt_state == 0:
                found = dfs(nxt)
                if found:
                    return found
        stack.pop()
        state[node] = 2
        return None

    for node in sorted(nodes):
        if state.get(node, 0) == 0:
            cycle = dfs(node)
            if cycle:
                return cycle
    return []


def topological_sort_rules(rules: Sequence[SynonymRule]) -> tuple[str, ...]:
    """Verify DAG acyclicity and return deterministic Kahn topological order."""
    cycle = detect_synonym_cycles(rules)
    if cycle:
        raise CycleDetectedError(
            f"Synonym graph contains cycle: {' -> '.join(cycle)}",
            details={"cycle_path": cycle},
        )
    indeg: dict[str, int] = {}
    adj: dict[str, list[str]] = {}
    for rule in rules:
        indeg.setdefault(rule.src, 0)
        indeg.setdefault(rule.dst, 0)
        indeg[rule.dst] += 1
        adj.setdefault(rule.src, []).append(rule.dst)

    ready = sorted(n for n, d in indeg.items() if d == 0)
    order: list[str] = []
    while ready:
        cur = ready.pop(0)
        order.append(cur)
        for nxt in sorted(adj.get(cur, ())):
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                ready.append(nxt)
                ready.sort()
    return tuple(order)


def format_core_signature(cores: Iterable[CoreSpec]) -> str:
    """Format canonical sorted multi-core conductor signature, e.g. '4x25+1x16'."""
    parts = [f"{c.count}x{c.area_mm2:g}" for c in cores]
    return "+".join(parts) if parts else "UNSPECIFIED"


def _has_repeated_ngram(seq: Sequence[str], ngram_size: int) -> bool:
    if ngram_size <= 1 or len(seq) < ngram_size:
        return False
    seen: set[tuple[str, ...]] = set()
    for i in range(len(seq) - ngram_size + 1):
        gram = tuple(seq[i : i + ngram_size])
        if gram in seen:
            return True
        seen.add(gram)
    return False


def _length_norm_score(raw_log_prob: float, length: int, alpha: float) -> float:
    denom = math.pow(max(1, length), alpha)
    return raw_log_prob / denom


def expand_rewrite_tree(
    lexed: LexedCableQuery,
    flame: FlameGradeSpec,
    rules: Sequence[SynonymRule],
    *,
    edition_id: str,
    config_hash: str,
    code_version: str,
    beam_width: int = 6,
    length_alpha: float = 0.65,
    ngram_block_size: int = 2,
    max_depth: int = 4,
    cache_hit: bool = False,
) -> RewriteTree:
    """Build canonicalized conductor-section-insulation rewrite tree from verified DAG."""
    topo_order = topological_sort_rules(rules)
    core_sig = format_core_signature(lexed.cores)
    root_sig = f"{flame.canonical_model}:{core_sig}:{lexed.conductor_material}"
    cache_key = hashlib.sha256(
        f"{code_version}|{edition_id}|{config_hash}|{root_sig}".encode("utf-8")
    ).hexdigest()[:20]

    adj: dict[str, list[SynonymRule]] = {}
    for rule in rules:
        adj.setdefault(rule.src, []).append(rule)
    for src in adj:
        adj[src].sort(key=lambda r: (-r.weight, r.dst))

    def _beam_expand(start_node: str) -> list[tuple[tuple[str, ...], float, int, tuple[str, ...]]]:
        beam: list[tuple[tuple[str, ...], float, int, tuple[str, ...]]] = [
            ((start_node,), 0.0, 0, ("exact_match",))
        ]
        completed: list[tuple[tuple[str, ...], float, int, tuple[str, ...]]] = list(beam)
        for _ in range(max_depth):
            next_beam: list[tuple[tuple[str, ...], float, int, tuple[str, ...]]] = []
            for path, log_p, s_delta, rels in beam:
                tail = path[-1]
                for edge in adj.get(tail, ()):
                    if edge.dst in path:
                        continue
                    cand_path = path + (edge.dst,)
                    if _has_repeated_ngram(cand_path, ngram_block_size):
                        continue
                    step_lp = math.log(max(min(edge.weight, 0.9999), 1e-4))
                    cand_lp = log_p + step_lp
                    entry = (cand_path, cand_lp, s_delta + edge.safety_delta, rels + (edge.relation,))
                    next_beam.append(entry)
                    completed.append(entry)
            if not next_beam:
                break
            next_beam.sort(
                key=lambda item: _length_norm_score(item[1], len(item[0]), length_alpha),
                reverse=True,
            )
            beam = next_beam[:beam_width]
        return completed

    prefix_paths = _beam_expand(flame.canonical_prefix)
    family_paths = _beam_expand(flame.canonical_family)

    seen_models: dict[str, RewriteBranch] = {}
    branch_idx = 0
    for p_path, p_lp, p_delta, p_rels in prefix_paths:
        target_prefix = p_path[-1]
        for f_path, f_lp, f_delta, f_rels in family_paths:
            target_family = f_path[-1]
            if target_family in {"BTTZ", "BTLY", "NG-A"}:
                model = target_family
            elif target_prefix == "NONE":
                model = target_family
            else:
                model = f"{target_prefix}-{target_family}"
            total_lp = p_lp + f_lp
            total_len = len(p_path) + len(f_path) - 1
            norm_score = _length_norm_score(total_lp, total_len, length_alpha)
            if model in seen_models and seen_models[model].length_normalized_score >= norm_score:
                continue
            branch_idx += 1
            canonical_query = f"{model} {core_sig} {lexed.conductor_material}".strip()
            seen_models[model] = RewriteBranch(
                branch_id=f"BR-{branch_idx:03d}",
                rewritten_model=model,
                core_signature=core_sig,
                canonical_query=canonical_query,
                path_tokens=p_path + f_path,
                raw_log_prob=total_lp,
                length_normalized_score=norm_score,
                safety_delta=p_delta + f_delta,
                relation_chain=tuple(dict.fromkeys(p_rels + f_rels)),
            )

    ranked_branches = sorted(
        seen_models.values(),
        key=lambda b: (b.length_normalized_score, b.safety_delta, b.rewritten_model),
        reverse=True,
    )[: max(beam_width * 2, 8)]

    diagnostics: list[str] = []
    if any(c.source_unit == "AWG" for c in lexed.cores):
        diagnostics.append("AWG_SNAPPED_TO_IEC60228")
    return RewriteTree(
        root_signature=root_sig,
        edition_id=edition_id,
        config_hash=config_hash,
        cache_key=cache_key,
        cache_hit=cache_hit,
        branches=tuple(ranked_branches),
        topological_order=topo_order,
        diagnostics=tuple(diagnostics),
        metadata={"rule_count": len(rules)},
    )
