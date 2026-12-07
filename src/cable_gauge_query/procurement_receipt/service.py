"""Public service facade for M8 procurement receipt intake.

Typical usage::

    service = ProcurementReceiptService(state_dir="/tmp/state")
    receipt = service.submit({
        "inquiry_id": "PINQ-001",
        "raw_query": "高压铜芯阻燃 WDZA-YJV 8.7/15kV 3x240+1x120",
        "required_ampacity_a": 420.0,
        "candidates": [ ... SkuCandidate rows ... ],
        "withdrawals": [ ... cert withdrawal rows ... ],
        "as_of": "2026-12-07T08:00:00Z",
    })
    receipt.to_dict()["selection_result"]["selected_sku_id"]

The service is intentionally a thin orchestrator: the HV copper flame-retardant
selection itself is executed by the original procurement rewrite entry
(``CableQueryPipeline.rewrite_and_rank``, M1..M7).  This layer adds candidate
triage, hard interception reasons, certificate-withdrawal enforcement, and
idempotent receipt issuance.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..ampacity_match_scorer.contracts import SkuCandidate
from ..core.cable_store import load_defaults_config, resolve_state_dir, utc_now_iso
from .contracts import (
    RECOGNIZED_ENTRY,
    REASON_INQUIRY_ALUMINUM,
    REASON_INQUIRY_LOW_VOLTAGE,
    ROUTE_ALUMINUM_INQUIRY,
    ROUTE_HV_CU_FLAME_REWRITE,
    ROUTE_HV_CU_REWRITE,
    ROUTE_LOW_VOLTAGE_INQUIRY,
    STATUS_INTERCEPTED,
    STATUS_NO_SELECTION,
    STATUS_SELECTED,
    ProcurementInquiry,
    ProcurementReceipt,
    ProcurementReceiptNotFoundError,
    CertWithdrawal,
    InterceptionRecord,
    SelectionResult,
)
from .store import ProcurementStore
from .triage import (
    DEFAULT_TRIAGE_CONFIG,
    classify_conductor,
    extract_query_voltage,
    triage_candidates,
)


def canonical_json(payload: Any) -> str:
    return json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )


def sku_evidence_dict(sku: SkuCandidate) -> dict[str, Any]:
    return {
        "sku_id": sku.sku_id,
        "family": sku.family,
        "flame_code": sku.flame_code,
        "flame_tier": sku.flame_tier,
        "fire_survival_min": sku.fire_survival_min,
        "halogen_free": sku.halogen_free,
        "armored": sku.armored,
        "conductor": sku.conductor,
        "cores": [[int(c), float(a)] for c, a in sku.cores],
        "voltage_kv": sku.voltage_kv,
        "ampacity_a": sku.ampacity_a,
        "base_logit": sku.base_logit,
        "bm25_raw": sku.bm25_raw,
    }


class ProcurementReceiptService:
    """Issues idempotent procurement selection receipts with candidate triage."""

    def __init__(
        self,
        *,
        state_dir: Path | str | None = None,
        pipeline: Any | None = None,
        config: dict[str, Any] | None = None,
    ) -> None:
        self.pipeline = pipeline
        self.config = config or (getattr(pipeline, "config", None) if pipeline else None) or load_defaults_config()
        resolved = resolve_state_dir(
            state_dir or (getattr(pipeline, "state_dir", None) if pipeline else None)
        )
        self.state_dir = resolved
        self.store = ProcurementStore(resolved)
        triage_cfg = dict(DEFAULT_TRIAGE_CONFIG)
        triage_cfg.update(self.config.get("procurement", {}) or {})
        self.triage_config = triage_cfg

    # -- pipeline wiring (lazy to avoid an import cycle) ---------------------

    def _get_pipeline(self) -> Any:
        if self.pipeline is None:
            from ..pipeline import CableQueryPipeline

            self.pipeline = CableQueryPipeline(state_dir=self.state_dir, config=self.config)
        return self.pipeline

    # -- input coercion ------------------------------------------------------

    @staticmethod
    def _coerce_candidates(raw: Any) -> list[SkuCandidate] | None:
        if raw is None:
            return None
        result: list[SkuCandidate] = []
        allowed = {f.name for f in dataclasses.fields(SkuCandidate)}
        for item in raw:
            if isinstance(item, SkuCandidate):
                result.append(item)
            elif isinstance(item, Mapping):
                kwargs: dict[str, Any] = {k: v for k, v in item.items() if k in allowed}
                if "cores" in kwargs and kwargs["cores"] is not None:
                    normalized_cores: list[tuple[int, float]] = []
                    for core in kwargs["cores"]:
                        if isinstance(core, Mapping):
                            normalized_cores.append(
                                (int(core.get("count", 1)), float(core.get("area_mm2", core.get("area", 0.0))))
                            )
                        else:
                            normalized_cores.append((int(core[0]), float(core[1])))
                    kwargs["cores"] = tuple(normalized_cores)
                result.append(SkuCandidate(**kwargs))
            else:
                raise ValueError(f"Unsupported candidate payload: {type(item)!r}")
        return result

    @staticmethod
    def _coerce_withdrawals(raw: Any) -> list[CertWithdrawal]:
        if not raw:
            return []
        result: list[CertWithdrawal] = []
        for item in raw:
            if isinstance(item, CertWithdrawal):
                result.append(item)
            elif isinstance(item, Mapping):
                result.append(CertWithdrawal.from_mapping(item))
            else:
                raise ValueError(f"Unsupported withdrawal payload: {type(item)!r}")
        return result

    def register_withdrawals(self, records: Sequence[Any]) -> list[CertWithdrawal]:
        """Upsert certificate withdrawal records into the WAL registry."""
        coerced = self._coerce_withdrawals(records)
        for record in coerced:
            if record.attribute not in {"halogen_free", "armored"}:
                # The rule set only covers LSZH / armor proof withdrawals; keep
                # the record but the triage only enforces those two attributes.
                pass
            self.store.upsert_withdrawal(record)
        return self.store.list_withdrawals()

    def list_withdrawals(self) -> list[CertWithdrawal]:
        return self.store.list_withdrawals()

    # -- evidence / idempotency ---------------------------------------------

    def _active_edition(self, pipe: Any) -> tuple[str, str]:
        try:
            _ver, active = pipe.deploy.current_state()
        except Exception:  # pragma: no cover - defensive for minimal fakes
            active = None
        if active is not None:
            return str(active.edition_id), str(active.config_hash)
        return (
            str(self.config.get("default_edition_id", "ed-2026-q4-v1")),
            "",
        )

    def _build_evidence_digest(
        self,
        *,
        inquiry_id: str | None,
        raw_query: str,
        required_ampacity_a: float,
        voltage_override: str | None,
        conductor_override: str | None,
        context: str | None,
        customer: str | None,
        candidates: Sequence[SkuCandidate],
        withdrawals: Sequence[CertWithdrawal],
        edition_id: str,
        edition_hash: str,
    ) -> str:
        payload = {
            "schema_version": "procurement-receipt/1.0",
            "inquiry": {
                "inquiry_id": inquiry_id,
                "raw_query": raw_query,
                "required_ampacity_a": float(required_ampacity_a),
                "voltage_class_override": voltage_override,
                "conductor_override": conductor_override,
                "context": context,
                "customer": customer,
            },
            "candidates": [
                sku_evidence_dict(s) for s in sorted(candidates, key=lambda s: s.sku_id)
            ],
            "withdrawals": [
                w.to_dict() for w in sorted(withdrawals, key=lambda w: w.withdrawal_id)
            ],
            "edition_id": edition_id,
            "edition_config_hash": edition_hash,
            "triage_config": self.triage_config,
        }
        return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()

    # -- classification (shared by submit / preview) ------------------------

    def _classify(self, pipe: Any, raw_query: str, voltage_override: str | None,
                  conductor_override: str | None) -> tuple[Any, Any, dict[str, Any], str, str, bool]:
        lexed = pipe.lexer.lex(raw_query)
        flame = pipe.flame_norm.normalize(lexed)
        voltage_info = extract_query_voltage(
            lexed.normalized_query,
            lexed.voltage_kv,
            voltage_override,
            hv_min_kv=float(self.triage_config["high_voltage_min_kv"]),
        )
        conductor_level = classify_conductor(lexed.conductor_material, conductor_override)
        normalized = lexed.normalized_query
        is_flame = bool(
            flame.flame_tier > 0
            or flame.halogen_free
            or flame.fire_survival_min > 0
            or "阻燃" in normalized
            or "耐火" in normalized
        )
        if conductor_level == "Al":
            route = ROUTE_ALUMINUM_INQUIRY
        elif voltage_info["level"] == "LV":
            route = ROUTE_LOW_VOLTAGE_INQUIRY
        elif voltage_info["level"] == "HV":
            route = ROUTE_HV_CU_FLAME_REWRITE if is_flame else ROUTE_HV_CU_REWRITE
        else:
            # Voltage not declared: the procurement entry defaults to the
            # high-voltage copper flow and lets candidate-level voltage rules
            # reject low-voltage catalog entries.
            route = ROUTE_HV_CU_FLAME_REWRITE if is_flame else ROUTE_HV_CU_REWRITE
        return lexed, flame, voltage_info, conductor_level, route, is_flame

    # -- main entry ----------------------------------------------------------

    def submit(
        self,
        inquiry: ProcurementInquiry | Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> ProcurementReceipt:
        """Submit (or retry) a procurement inquiry and return its receipt.

        Repeated calls with the same ``inquiry_id`` (or identical content when
        no id is given) and unchanged evidence return the original receipt
        with ``reused=True`` and create no new issuance record.
        """
        payload: dict[str, Any] = {}
        if isinstance(inquiry, ProcurementInquiry):
            payload = inquiry.to_dict()
            payload["candidates"] = list(inquiry.candidates)
            payload["withdrawals"] = list(inquiry.withdrawals)
            if inquiry.idempotency_key:
                payload["idempotency_key"] = inquiry.idempotency_key
        elif isinstance(inquiry, Mapping):
            payload = dict(inquiry)
        if kwargs:
            payload.update(kwargs)

        raw_query = str(payload.get("raw_query", payload.get("query", "")) or "")
        if not raw_query.strip():
            # Delegate to the lexer so the canonical LEXER_INVALID_INPUT / 422
            # error is raised for empty inquiries.
            pipe = self._get_pipeline()
            pipe.lexer.lex(raw_query)
            raise ValueError("raw_query must not be empty")

        inquiry_id = payload.get("inquiry_id")
        inquiry_id = str(inquiry_id) if inquiry_id else None
        required_ampacity = float(payload.get("required_ampacity_a", payload.get("ampacity", 0.0)) or 0.0)
        as_of = str(payload.get("as_of") or utc_now_iso())
        voltage_override = payload.get("voltage_class") or payload.get("voltage")
        conductor_override = payload.get("conductor")
        context = payload.get("context")
        customer = payload.get("customer")
        explicit_key = payload.get("idempotency_key")

        pipe = self._get_pipeline()

        candidates = self._coerce_candidates(payload.get("candidates"))
        if candidates is None:
            candidates = list(pipe.catalog)
        inline_withdrawals = self._coerce_withdrawals(payload.get("withdrawals"))
        if inline_withdrawals:
            self.register_withdrawals(inline_withdrawals)
        withdrawals = self.store.list_withdrawals()

        lexed, flame, voltage_info, conductor_level, route, is_flame = self._classify(
            pipe, raw_query, voltage_override, conductor_override
        )
        edition_id, edition_hash = self._active_edition(pipe)

        evidence_digest = self._build_evidence_digest(
            inquiry_id=inquiry_id,
            raw_query=raw_query,
            required_ampacity_a=required_ampacity,
            voltage_override=str(voltage_override) if voltage_override else None,
            conductor_override=str(conductor_override) if conductor_override else None,
            context=str(context) if context else None,
            customer=str(customer) if customer else None,
            candidates=candidates,
            withdrawals=withdrawals,
            edition_id=edition_id,
            edition_hash=edition_hash,
        )
        receipt_key = str(explicit_key) if explicit_key else f"{inquiry_id or 'AUTO'}:{evidence_digest}"

        existing = self.store.get_receipt_by_key(receipt_key)
        if existing is not None:
            self.store.bump_reuse_count(receipt_key)
            existing.reused = True
            return existing

        issued_at = utc_now_iso()
        receipt_id = f"RCP-{evidence_digest[:12]}-{uuid.uuid4().hex[:6]}"
        journal_trace_id = f"TRACE-RECEIPT-{receipt_id}"

        classification = {
            "raw_query": raw_query,
            "normalized_query": lexed.normalized_query,
            "voltage": voltage_info,
            "conductor": conductor_level,
            "lexer_conductor_material": lexed.conductor_material,
            "lexer_voltage_kv": lexed.voltage_kv,
            "total_copper_area_mm2": lexed.total_copper_area_mm2,
            "cores": [
                {"count": c.count, "area_mm2": c.area_mm2, "role": c.role}
                for c in lexed.cores
            ],
            "flame_retardant_required": is_flame,
            "flame_spec": flame.to_dict(),
            "as_of": as_of,
        }
        routing = {
            "entry": RECOGNIZED_ENTRY,
            "entry_label": "原采购改写入口 (pipeline.rewrite_and_rank / cli rewrite / POST /api/v1/cable/query/rewrite)",
            "route": route,
            "high_voltage_inquiry": voltage_info["level"] == "HV",
            "copper_conductor_inquiry": conductor_level == "Cu",
            "flame_retardant_inquiry": is_flame,
            "original_entry_invoked": False,
            "evidence_digest": evidence_digest,
        }

        interceptions: list[InterceptionRecord] = []
        selection: SelectionResult | None = None
        triage_dict: dict[str, Any] = {}
        rewrite_result: dict[str, Any] | None = None
        status = STATUS_NO_SELECTION
        selected_sku_id: str | None = None
        diagnostics: list[str] = []

        if route in {ROUTE_LOW_VOLTAGE_INQUIRY, ROUTE_ALUMINUM_INQUIRY}:
            if route == ROUTE_LOW_VOLTAGE_INQUIRY:
                code = REASON_INQUIRY_LOW_VOLTAGE
                text = (
                    f"询单电压分类为低压（{voltage_info}），本回执入口仅受理高压铜芯阻燃询单；"
                    "低压线不得入选，未调用高压选型改写。"
                )
                category = "inquiry_voltage"
            else:
                code = REASON_INQUIRY_ALUMINUM
                text = (
                    "询单导体分类为铝芯（Al）；高压铜芯阻燃采购入口不得为铝芯线签发选型结果，"
                    "铝芯线不能入选。"
                )
                category = "inquiry_conductor"
            interceptions.append(
                InterceptionRecord(
                    candidate_id="INQUIRY",
                    candidate_model=flame.canonical_model,
                    reason_code=code,
                    reason=text,
                    category=category,
                    source="intake",
                    details={"voltage": voltage_info, "conductor": conductor_level},
                )
            )
            status = STATUS_INTERCEPTED
            triage_dict = {
                "policy": "intake_route_guard",
                "evaluated_count": len(candidates),
                "recognition_count": 0,
                "interception_only_count": len(candidates),
                "recognition_candidate_ids": [],
                "interception_only_candidate_ids": [s.sku_id for s in candidates],
                "decisions": [],
                "route_blocked_at_intake": True,
            }
            diagnostics.append(f"ROUTE_BLOCKED:{route}")
        else:
            report = triage_candidates(
                lexed=lexed,
                flame=flame,
                query_voltage_level=voltage_info["level"],
                candidates=candidates,
                withdrawals=withdrawals,
                as_of=as_of,
                config=self.triage_config,
            )
            triage_dict = report.to_dict()
            interceptions.extend(report.triage_interceptions)

            rewrite_result = pipe.rewrite_and_rank(
                raw_query,
                required_ampacity_a=required_ampacity,
                query_id=inquiry_id or f"PINQ-{evidence_digest[:10]}",
                pool=report.recognition_skus,
            )
            routing["original_entry_invoked"] = True
            routing["rewrite_trace_id"] = rewrite_result.get("trace_id")

            gate = rewrite_result.get("gate_evaluation", {})
            ranking = list(
                rewrite_result.get("ampacity_ranking", {}).get("ranked_matches", [])
            )
            recognition_set = set(report.recognition_ids)
            ranking = [m for m in ranking if m.get("sku_id") in recognition_set]

            for slip in gate.get("block_slips", []):
                candidate_id = str(slip.get("candidate_id", ""))
                code = str(slip.get("block_reason", "BLOCKED"))
                violations = tuple(slip.get("violations", ()))
                if code == "OOD_REJECTED":
                    category = "ood"
                    text = (
                        f"原采购改写入口 M4 门控拒识候选 {candidate_id}：{'; '.join(violations)}"
                    )
                elif code == "LOW_FLAME_DOWNGRADE_BLOCKED":
                    category = "safety_downgrade"
                    text = (
                        f"候选 {candidate_id}（{slip.get('candidate_model', '')}）安全规格低于询单 "
                        f"{slip.get('requested_model', '')}：{'; '.join(violations)}；不得入选。"
                    )
                else:
                    category = "gate_hold"
                    text = f"候选 {candidate_id} 未通过 M4 门控（{code}）：{'; '.join(violations)}"
                interceptions.append(
                    InterceptionRecord(
                        candidate_id=candidate_id,
                        candidate_model=str(slip.get("candidate_model", "")),
                        reason_code=code,
                        reason=text,
                        category=category,
                        source="M4_GATE",
                        details={
                            "slip_id": slip.get("slip_id"),
                            "violations": list(violations),
                            "calibrated_confidence": slip.get("calibrated_confidence"),
                            "ood_energy": slip.get("ood_energy"),
                            "feature_distance": slip.get("feature_distance"),
                            "severity": slip.get("severity"),
                        },
                    )
                )

            if ranking:
                selected_sku_id = str(ranking[0]["sku_id"])
                status = STATUS_SELECTED
            else:
                status = STATUS_NO_SELECTION
                diagnostics.append("NO_SELECTABLE_CANDIDATE")

            selection = SelectionResult(
                status=status,
                selected_sku_id=selected_sku_id,
                ranked_matches=tuple(ranking),
                recognized_entry=RECOGNIZED_ENTRY,
                rewrite_trace_id=str(rewrite_result.get("trace_id")) if rewrite_result else None,
                cache_fingerprint=str(rewrite_result.get("cache_fingerprint")) if rewrite_result else None,
                recognition_candidate_ids=tuple(report.recognition_ids),
                gate_status=gate.get("gate_status"),
            )
            diagnostics.extend(flame.diagnostics or ())
            diagnostics.extend(gate.get("diagnostics", ()) or ())

        receipt = ProcurementReceipt(
            receipt_id=receipt_id,
            inquiry_id=inquiry_id or f"AUTO-{evidence_digest[:10]}",
            issued_at=issued_at,
            as_of=as_of,
            evidence_digest=evidence_digest,
            idempotency_key=receipt_key,
            route=route,
            status=status,
            selected_sku_id=selected_sku_id,
            classification=classification,
            routing=routing,
            triage=triage_dict,
            selection_result=selection,
            interceptions=tuple(interceptions),
            rewrite_result=rewrite_result,
            journal_trace_id=journal_trace_id,
            issuance_seq=None,
            reused=False,
            diagnostics=tuple(diagnostics),
        )

        # Hash-chained audit event for the issuance (one per new receipt only).
        try:
            upstream_digest, _cache_fp = pipe.journal.build_fingerprint(
                edition_id=edition_id,
                config_hash=edition_hash,
                upstream_payload={
                    "receipt_key": receipt_key,
                    "evidence_digest": evidence_digest,
                    "route": route,
                    "selected_sku_id": selected_sku_id,
                },
            )
            pipe.journal.record_event(
                trace_id=journal_trace_id,
                event_type="RECEIPT_ISSUED",
                edition_id=edition_id,
                config_hash=edition_hash,
                upstream_digest=upstream_digest,
                summary={
                    "receipt_id": receipt_id,
                    "inquiry_id": receipt.inquiry_id,
                    "route": route,
                    "status": status,
                    "selected_sku_id": selected_sku_id,
                    "recognition_count": triage_dict.get("recognition_count", 0),
                    "interception_count": len(interceptions),
                    "evidence_digest": evidence_digest,
                },
            )
        except Exception:  # pragma: no cover - audit logging must not break issuance
            pass

        try:
            seq = self.store.save_receipt_issuance(receipt, journal_trace_id=journal_trace_id)
        except sqlite3.IntegrityError:
            winner = self.store.get_receipt_by_key(receipt_key)
            if winner is not None:
                self.store.bump_reuse_count(receipt_key)
                winner.reused = True
                return winner
            raise
        receipt.issuance_seq = seq
        # Refresh the persisted snapshot so issuance_seq is recorded.
        self._refresh_receipt_snapshot(receipt)
        return receipt

    def _refresh_receipt_snapshot(self, receipt: ProcurementReceipt) -> None:
        """Rewrite the receipt JSON snapshot after the issuance seq is known."""
        import sqlite3 as _sq

        with self.store.db.begin_immediate() as conn:
            conn.execute(
                "UPDATE procurement_receipts SET receipt_json = ? WHERE receipt_key = ?",
                (
                    json.dumps(receipt.to_dict(), ensure_ascii=False, sort_keys=True),
                    receipt.idempotency_key,
                ),
            )

    # -- read APIs -----------------------------------------------------------

    def get_receipt(self, receipt_id: str) -> ProcurementReceipt:
        receipt = self.store.get_receipt_by_id(receipt_id)
        if receipt is None:
            raise ProcurementReceiptNotFoundError(
                f"Procurement receipt not found: {receipt_id}",
                details={"receipt_id": receipt_id},
            )
        return receipt

    def get_inquiry_receipt(self, inquiry_id: str) -> ProcurementReceipt:
        receipt = self.store.get_latest_receipt_by_inquiry(inquiry_id)
        if receipt is None:
            raise ProcurementReceiptNotFoundError(
                f"No procurement receipt for inquiry: {inquiry_id}",
                details={"inquiry_id": inquiry_id},
            )
        return receipt

    def list_receipts(self, inquiry_id: str | None = None, limit: int = 100) -> list[ProcurementReceipt]:
        return self.store.list_receipts(inquiry_id=inquiry_id, limit=limit)

    def issuance_count(self, inquiry_id: str | None = None) -> int:
        return self.store.issuance_count(inquiry_id)

    def list_issuances(self, inquiry_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return self.store.list_issuances(inquiry_id=inquiry_id, limit=limit)

    # -- dry-run triage for callers that want the system judgment first ------

    def preview_triage(self, inquiry: ProcurementInquiry | Mapping[str, Any] | None = None,
                       **kwargs: Any) -> dict[str, Any]:
        """Classify an inquiry and run triage without issuing/persisting a receipt."""
        payload: dict[str, Any] = dict(inquiry) if isinstance(inquiry, Mapping) else {}
        if isinstance(inquiry, ProcurementInquiry):
            payload = inquiry.to_dict()
            payload["candidates"] = list(inquiry.candidates)
            payload["withdrawals"] = list(inquiry.withdrawals)
        payload.update(kwargs)
        raw_query = str(payload.get("raw_query", payload.get("query", "")) or "")
        pipe = self._get_pipeline()
        candidates = self._coerce_candidates(payload.get("candidates")) or list(pipe.catalog)
        withdrawals = self._coerce_withdrawals(payload.get("withdrawals"))
        as_of = str(payload.get("as_of") or utc_now_iso())
        lexed, flame, voltage_info, conductor_level, route, is_flame = self._classify(
            pipe, raw_query, payload.get("voltage_class") or payload.get("voltage"),
            payload.get("conductor"),
        )
        report = triage_candidates(
            lexed=lexed, flame=flame, query_voltage_level=voltage_info["level"],
            candidates=candidates, withdrawals=withdrawals, as_of=as_of,
            config=self.triage_config,
        )
        return {
            "route": route,
            "classification": {
                "voltage": voltage_info,
                "conductor": conductor_level,
                "flame_retardant_required": is_flame,
                "canonical_model": flame.canonical_model,
            },
            "triage": report.to_dict(),
        }


# Human-readable alias for callers that prefer the "intake" vocabulary.
ProcurementIntakeService = ProcurementReceiptService
ProcurementService = ProcurementReceiptService
ReceiptService = ProcurementReceiptService

# Method aliases for alternative caller vocabularies.
ProcurementReceiptService.process = ProcurementReceiptService.submit
ProcurementReceiptService.issue = ProcurementReceiptService.submit
ProcurementReceiptService.create_receipt = ProcurementReceiptService.submit
ProcurementReceiptService.fetch_receipt = ProcurementReceiptService.get_receipt
