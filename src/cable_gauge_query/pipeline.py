"""End-to-end orchestration pipeline wiring M1..M7 for cable query rewriting and governance."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any, Sequence

from .ampacity_match_scorer.contracts import SkuCandidate
from .ampacity_match_scorer.service import AmpacityMatchScorerService
from .awg_gauge_lexer.service import AwgGaugeLexerService
from .cable_dict_deploy.service import CableDictDeployService
from .cable_syngraph.contracts import SynonymRule
from .cable_syngraph.service import SynonymGraphService
from .cable_syngraph.synonym_dag import DEFAULT_SYNONYM_RULES
from .cable_trace_journal.service import CableTraceJournalService
from .core.cable_store import (
    CableGaugeError,
    load_defaults_config,
    locate_project_root,
    resolve_state_dir,
)
from .flame_grade_norm.service import FlameGradeNormService
from .sheath_block_gate.contracts import CandidateSafetyProfile
from .sheath_block_gate.service import SheathBlockGateService


def load_catalog_skus(catalog_path: Path | str | None = None) -> list[SkuCandidate]:
    """Load SKU catalog JSON from sample_data or an explicit path."""
    path = (
        Path(catalog_path)
        if catalog_path
        else locate_project_root() / "sample_data" / "cable_catalog_skus.json"
    )
    with path.open("r", encoding="utf-8") as fh:
        payload = json.load(fh)
    result: list[SkuCandidate] = []
    for row in payload.get("skus", []):
        cores = tuple((int(c["count"]), float(c["area_mm2"])) for c in row.get("cores", []))
        result.append(
            SkuCandidate(
                sku_id=str(row["sku_id"]),
                family=str(row["family"]),
                flame_code=str(row["flame_code"]),
                flame_tier=int(row["flame_tier"]),
                fire_survival_min=int(row["fire_survival_min"]),
                halogen_free=bool(row["halogen_free"]),
                armored=bool(row["armored"]),
                conductor=str(row["conductor"]),
                cores=cores,
                voltage_kv=str(row["voltage_kv"]),
                ampacity_a=float(row["ampacity_a"]),
                base_logit=float(row["base_logit"]),
                bm25_raw=float(row["bm25_raw"]),
            )
        )
    return result


class CableQueryPipeline:
    """Coordinates M1..M7 services without merging their internal implementations."""

    def __init__(
        self,
        *,
        state_dir: Path | str | None = None,
        config_path: Path | str | None = None,
        catalog_path: Path | str | None = None,
    ) -> None:
        self.config = load_defaults_config(config_path)
        self.state_dir = resolve_state_dir(state_dir)
        self.catalog = load_catalog_skus(catalog_path)

        self.lexer = AwgGaugeLexerService(self.config)
        self.flame_norm = FlameGradeNormService()
        self.syngraph = SynonymGraphService(self.config)
        self.gate = SheathBlockGateService(self.config)
        self.scorer = AmpacityMatchScorerService(self.config)
        self.journal = CableTraceJournalService(
            state_dir=self.state_dir,
            code_version=str(self.config.get("code_version", "cable-gauge-query/0.1.0")),
        )
        self.deploy = CableDictDeployService(
            state_dir=self.state_dir,
            syngraph=self.syngraph,
            gate=self.gate,
            scorer=self.scorer,
            journal=self.journal,
            config=self.config,
        )
        self.deploy.bootstrap_default_edition(DEFAULT_SYNONYM_RULES)

    def _select_candidate_pool(
        self,
        total_area_mm2: float,
        candidates: Sequence[SkuCandidate] | None = None,
    ) -> list[SkuCandidate]:
        pool = list(candidates) if candidates is not None else list(self.catalog)
        if total_area_mm2 <= 0.0:
            return pool[:4]
        scored_dist = sorted(
            pool,
            key=lambda s: abs(sum(c * a for c, a in s.cores) - total_area_mm2),
        )
        # Keep closest geometric matches so downgrade checks surface realistic wrong-flame traps
        return scored_dist[:6]

    def rewrite_and_rank(
        self,
        raw_query: str,
        *,
        required_ampacity_a: float = 0.0,
        candidates: Sequence[SkuCandidate] | None = None,
        query_id: str | None = None,
    ) -> dict[str, Any]:
        """Run full M1->M2->M3->M4->M5->M7 query rewrite, downgrade gate, and ranking."""
        qid = query_id or f"Q-{uuid.uuid4().hex[:8]}"
        lexed = self.lexer.lex(raw_query)
        flame = self.flame_norm.normalize(lexed)
        tree = self.syngraph.build_rewrite_tree(lexed, flame)

        pool = self._select_candidate_pool(lexed.total_copper_area_mm2, candidates)
        safety_profiles = [
            CandidateSafetyProfile(
                candidate_id=s.sku_id,
                model_code=f"{s.flame_code}-{s.family}" if s.flame_code != "NONE" else s.family,
                flame_tier=s.flame_tier,
                fire_survival_min=s.fire_survival_min,
                halogen_free=s.halogen_free,
                armored=s.armored,
                raw_logit=s.base_logit,
                total_area_mm2=sum(cnt * area for cnt, area in s.cores),
                known_insulation=True,
            )
            for s in pool
        ]
        gate_res = self.gate.evaluate(
            flame,
            safety_profiles,
            total_area_mm2=lexed.total_copper_area_mm2,
            has_known_gauge=bool(lexed.cores),
        )
        score_res = self.scorer.score(
            query_cores=lexed.cores,
            query_conductor=lexed.conductor_material,
            required_ampacity_a=required_ampacity_a,
            rewrite_tree=tree,
            gate_result=gate_res,
            candidates=pool,
        )

        upstream_digest, cache_fp = self.journal.build_fingerprint(
            edition_id=tree.edition_id,
            config_hash=tree.config_hash,
            upstream_payload={
                "query": lexed.normalized_query,
                "canonical_model": flame.canonical_model,
                "required_ampacity_a": required_ampacity_a,
            },
        )
        trace_id = f"TRACE-{qid}-{uuid.uuid4().hex[:6]}"
        trace_rec = self.journal.record_event(
            trace_id=trace_id,
            event_type="QUERY_REWRITE",
            edition_id=tree.edition_id,
            config_hash=tree.config_hash,
            upstream_digest=upstream_digest,
            summary={
                "query_id": qid,
                "canonical_model": flame.canonical_model,
                "gate_status": gate_res.gate_status,
                "blocked_count": len(gate_res.block_slips),
                "top_sku": score_res.ranked_matches[0].sku_id if score_res.ranked_matches else None,
            },
        )

        return {
            "query_id": qid,
            "trace_id": trace_rec.trace_id,
            "cache_fingerprint": cache_fp,
            "lexed": lexed.to_dict(),
            "flame_spec": flame.to_dict(),
            "rewrite_tree": tree.to_dict(),
            "gate_evaluation": gate_res.to_dict(),
            "ampacity_ranking": score_res.to_dict(),
        }

    def deploy_dictionary_edition(
        self,
        *,
        edition_id: str,
        expected_version: int,
        effective_from: str,
        effective_to: str | None,
        rules: Sequence[dict[str, Any]],
        gate_overrides: dict[str, Any] | None = None,
        scorer_overrides: dict[str, Any] | None = None,
        auto_close_previous: bool = False,
    ) -> dict[str, Any]:
        rule_objs = [SynonymRule(**r) for r in rules]
        receipt = self.deploy.deploy_edition(
            edition_id=edition_id,
            expected_version=expected_version,
            effective_from=effective_from,
            effective_to=effective_to,
            rules=rule_objs,
            gate_overrides=gate_overrides,
            scorer_overrides=scorer_overrides,
            auto_close_previous=auto_close_previous,
        )
        return receipt.to_dict()

    def rollback_dictionary_edition(
        self,
        *,
        target_edition_id: str,
        expected_version: int,
    ) -> dict[str, Any]:
        receipt = self.deploy.rollback_edition(
            target_edition_id=target_edition_id,
            expected_version=expected_version,
        )
        return receipt.to_dict()

    def run_demo(self) -> dict[str, Any]:
        """Run all standard procurement sample queries and verify trace lineage."""
        q_path = locate_project_root() / "sample_data" / "procurement_queries.json"
        with q_path.open("r", encoding="utf-8") as fh:
            batch = json.load(fh)

        results = []
        for item in batch.get("queries", []):
            res = self.rewrite_and_rank(
                item["raw_query"],
                required_ampacity_a=float(item.get("required_ampacity_a", 0.0)),
                query_id=str(item.get("query_id")),
            )
            results.append(
                {
                    "query_id": res["query_id"],
                    "canonical_model": res["flame_spec"]["canonical_model"],
                    "cores": res["lexed"]["cores"],
                    "top_rewrite": (
                        res["rewrite_tree"]["branches"][0]["canonical_query"]
                        if res["rewrite_tree"]["branches"]
                        else None
                    ),
                    "gate_status": res["gate_evaluation"]["gate_status"],
                    "blocked_slips": len(res["gate_evaluation"]["block_slips"]),
                    "top_sku": (
                        res["ampacity_ranking"]["ranked_matches"][0]["sku_id"]
                        if res["ampacity_ranking"]["ranked_matches"]
                        else None
                    ),
                    "trace_id": res["trace_id"],
                }
            )
        lineage = self.journal.verify_lineage().to_dict()
        return {
            "mode": "demo",
            "batch_id": batch.get("batch_id"),
            "processed_queries": len(results),
            "results": results,
            "lineage_verification": lineage,
        }

    def run_degraded_demo(self) -> dict[str, Any]:
        """Exercise dirty/degraded edge cases across /25/26/31/44/45/49/54."""
        edge_path = locate_project_root() / "sample_data" / "dirty_cable_edge_cases.json"
        with edge_path.open("r", encoding="utf-8") as fh:
            suite = json.load(fh)

        outcomes: list[dict[str, Any]] = []
        for case in suite.get("cases", []):
            cid = case["case_id"]
            if cid == "EDGE-SYNGRAPH-CYCLE":
                rules = [SynonymRule(**r) for r in case["cyclic_rules"]]
                try:
                    self.syngraph.sync_edition("ed-cycle-test", "badhash", rules)
                    outcomes.append({"case_id": cid, "handled": False})
                except CableGaugeError as exc:
                    outcomes.append({"case_id": cid, "handled": True, "error": exc.to_dict()})
            elif cid == "EDGE-EXTREME-LOGITS":
                err_metrics = self.scorer.oracle_compare(case["extreme_logits"])
                res = self.rewrite_and_rank(
                    case["raw_query"],
                    required_ampacity_a=float(case.get("required_ampacity_a", 0.0)),
                    query_id=cid,
                )
                outcomes.append(
                    {
                        "case_id": cid,
                        "handled": True,
                        "oracle_max_prob_err": err_metrics["max_prob_abs_err"],
                        "top_sku": res["ampacity_ranking"]["ranked_matches"][0]["sku_id"],
                    }
                )
            else:
                res = self.rewrite_and_rank(
                    case["raw_query"],
                    required_ampacity_a=float(case.get("required_ampacity_a", 0.0)),
                    query_id=cid,
                )
                spans_ok = all(
                    case["raw_query"][tok["span"][0] : tok["span"][1]] == tok["surface"]
                    for tok in res["lexed"]["tokens"]
                )
                outcomes.append(
                    {
                        "case_id": cid,
                        "handled": True,
                        "spans_aligned": spans_ok,
                        "gate_status": res["gate_evaluation"]["gate_status"],
                        "ood_rejected": res["gate_evaluation"]["ood_rejected"],
                        "blocked_slips": len(res["gate_evaluation"]["block_slips"]),
                        "illegal_bio_blocked": res["flame_spec"]["illegal_transitions_blocked"],
                    }
                )

        # Verify  optimistic lock conflict &  overlap guard &  cache drift
        cur_ver, active = self.deploy.current_state()
        lock_blocked = False
        try:
            self.deploy_dictionary_edition(
                edition_id="ed-stale-submit",
                expected_version=max(0, cur_ver - 1),
                effective_from="2027-01-01T00:00:00Z",
                effective_to="2027-06-01T00:00:00Z",
                rules=[r.to_dict() for r in DEFAULT_SYNONYM_RULES],
            )
        except CableGaugeError as exc:
            lock_blocked = exc.code == "OPTIMISTIC_LOCK_CONFLICT"

        overlap_blocked = False
        try:
            self.deploy_dictionary_edition(
                edition_id="ed-overlap-submit",
                expected_version=cur_ver,
                effective_from="2026-06-01T00:00:00Z",
                effective_to="2027-03-01T00:00:00Z",
                rules=[r.to_dict() for r in DEFAULT_SYNONYM_RULES],
            )
        except CableGaugeError as exc:
            overlap_blocked = exc.code == "EDITION_WINDOW_OVERLAP"

        cache_drift_blocked = False
        if active is not None:
            try:
                self.syngraph.verify_cache_signature(active.edition_id, "0000stalehash0000")
            except CableGaugeError as exc:
                cache_drift_blocked = exc.code == "CACHE_SIGNATURE_STALE"

        outcomes.append(
            {
                "case_id": "EDGE-WAL-LOCK-OVERLAP-CACHE",
                "optimistic_lock_blocked": lock_blocked,
                "window_overlap_blocked": overlap_blocked,
                "cache_drift_blocked": cache_drift_blocked,
            }
        )
        return {
            "mode": "degraded",
            "suite": suite.get("suite"),
            "cases": outcomes,
            "lineage_verification": self.journal.verify_lineage().to_dict(),
        }
