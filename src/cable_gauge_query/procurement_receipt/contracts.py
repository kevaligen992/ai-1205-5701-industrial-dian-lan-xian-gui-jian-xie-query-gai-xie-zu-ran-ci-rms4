"""Explicit data contracts for M8 (procurement_receipt).

The procurement intake layer turns a raw procurement inquiry into a persisted
selection receipt.  It owns four governance decisions that the M1..M7
pipeline does not make on its own:

1. Route high-voltage copper flame-retardant inquiries through the *original*
   procurement rewrite entry (``CableQueryPipeline.rewrite_and_rank``).
2. Hard-exclude low-voltage-rated and aluminum-conductor candidates from the
   selection and record explicit interception reasons on the receipt.
3. Triage the full candidate list into ``recognition`` candidates (allowed to
   enter M4/M5 recognition) and ``interception_only`` candidates (retained as
   interception evidence only), capping the number of near-wrong substitutes so
   a flood of approximate wrong generations neither fills the recognition
   quota nor masks anomalous inquiries.
4. Apply effective certificate-withdrawal records (halogen-free / armor) so a
   revoked model can no longer be selected on its stale proof.

Receipt issuance is idempotent on ``(inquiry_id, evidence_digest)``: a retried
inquiry whose evidence is unchanged reuses the original receipt and writes no
new issuance record.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from ..core.cable_store import CableGaugeError

RECEIPT_SCHEMA_VERSION = "procurement-receipt/1.0"

# ---------------------------------------------------------------------------
# Reason / route code table (stable machine codes; Chinese human text lives
# alongside in ``InterceptionRecord.reason``).
# ---------------------------------------------------------------------------

REASON_INQUIRY_INVALID = "PROCUREMENT_INQUIRY_INVALID"
REASON_RECEIPT_NOT_FOUND = "PROCUREMENT_RECEIPT_NOT_FOUND"

REASON_LOW_VOLTAGE_CANDIDATE = "LOW_VOLTAGE_CABLE_EXCLUDED"
REASON_ALUMINUM_CANDIDATE = "ALUMINUM_CONDUCTOR_EXCLUDED"
REASON_CERT_WITHDRAWN_HALOGEN_FREE = "CERT_WITHDRAWN_HALOGEN_FREE"
REASON_CERT_WITHDRAWN_ARMOR = "CERT_WITHDRAWN_ARMOR"
REASON_NEAR_WRONG_DEFERRED = "NEAR_WRONG_SUBSTITUTE_INTERCEPTION_ONLY"
REASON_SPEC_MISMATCH = "GEOMETRY_SPEC_MISMATCH"
REASON_SAFETY_DOWNGRADE = "LOW_FLAME_DOWNGRADE_BLOCKED"
REASON_OOD_REJECTED = "OOD_REJECTED"

REASON_INQUIRY_LOW_VOLTAGE = "LOW_VOLTAGE_INQUIRY_NOT_HIGH_VOLTAGE_ENTRY"
REASON_INQUIRY_ALUMINUM = "ALUMINUM_INQUIRY_OUT_OF_HIGH_VOLTAGE_COPPER_ENTRY"

ROUTE_HV_CU_FLAME_REWRITE = "HV_CU_FLAME_REWRITE"
ROUTE_HV_CU_REWRITE = "HV_CU_REWRITE"
ROUTE_LOW_VOLTAGE_INQUIRY = "LOW_VOLTAGE_INQUIRY_INTERCEPTED"
ROUTE_ALUMINUM_INQUIRY = "ALUMINUM_INQUIRY_INTERCEPTED"

ROLE_RECOGNITION = "recognition"
ROLE_INTERCEPTION_ONLY = "interception_only"

DECISION_RECOGNITION_COMPLIANT = "RECOGNITION_COMPLIANT"
DECISION_RECOGNITION_NEAR_WRONG_TRAP = "RECOGNITION_NEAR_WRONG_TRAP"
DECISION_INTERCEPT_LOW_VOLTAGE = "INTERCEPTION_LOW_VOLTAGE"
DECISION_INTERCEPT_ALUMINUM = "INTERCEPTION_ALUMINUM"
DECISION_INTERCEPT_CERT_WITHDRAWN = "INTERCEPTION_CERT_WITHDRAWN"
DECISION_INTERCEPT_NEAR_WRONG_OVER_QUOTA = "INTERCEPTION_NEAR_WRONG_OVER_QUOTA"
DECISION_INTERCEPT_SPEC_MISMATCH = "INTERCEPTION_SPEC_MISMATCH"

STATUS_SELECTED = "SELECTED"
STATUS_NO_SELECTION = "NO_SELECTION"
STATUS_INTERCEPTED = "INTERCEPTED"

RECOGNIZED_ENTRY = "cable_gauge_query.pipeline.CableQueryPipeline.rewrite_and_rank"

ATTRIBUTE_HALOGEN_FREE = "halogen_free"
ATTRIBUTE_ARMORED = "armored"
CERT_ATTRIBUTES = (ATTRIBUTE_HALOGEN_FREE, ATTRIBUTE_ARMORED)


class ProcurementReceiptError(CableGaugeError):
    """Base error for the procurement receipt subsystem."""

    code = "PROCUREMENT_RECEIPT_ERROR"
    http_status = 400


class ProcurementInquiryError(ProcurementReceiptError):
    code = REASON_INQUIRY_INVALID
    http_status = 422


class ProcurementReceiptNotFoundError(ProcurementReceiptError):
    code = REASON_RECEIPT_NOT_FOUND
    http_status = 404


# ---------------------------------------------------------------------------
# Domain records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CertWithdrawal:
    """A late-arriving or scheduled withdrawal of an LSZH/armor proof.

    Effectiveness follows the half-open window ``[effective_from, effective_to)``;
    ``effective_to is None`` means the withdrawal remains in force.
    """

    withdrawal_id: str
    sku_id: str
    attribute: str
    effective_from: str
    effective_to: str | None = None
    reason: str = ""
    received_at: str | None = None
    source: str = "registry"

    def to_dict(self) -> dict[str, Any]:
        return {
            "withdrawal_id": self.withdrawal_id,
            "sku_id": self.sku_id,
            "attribute": self.attribute,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "reason": self.reason,
            "received_at": self.received_at,
            "source": self.source,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "CertWithdrawal":
        effective_from = data.get("effective_from", data.get("effective_start", data.get("effective_at", "")))
        return cls(
            withdrawal_id=str(data["withdrawal_id"]),
            sku_id=str(data["sku_id"]),
            attribute=str(data.get("attribute", "")),
            effective_from=str(effective_from),
            effective_to=data.get("effective_to") or data.get("effective_end") or None,
            reason=str(data.get("reason", "") or ""),
            received_at=data.get("received_at") or data.get("arrived_at") or None,
            source=str(data.get("source", "registry") or "registry"),
        )


@dataclass(frozen=True)
class ProcurementInquiry:
    """Normalized procurement inquiry submission."""

    raw_query: str
    inquiry_id: str | None = None
    required_ampacity_a: float = 0.0
    as_of: str | None = None
    voltage_class: str | None = None
    conductor: str | None = None
    context: str | None = None
    customer: str | None = None
    idempotency_key: str | None = None
    candidates: tuple[Any, ...] = ()
    withdrawals: tuple[Any, ...] = ()

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "ProcurementInquiry":
        raw_query = data.get("raw_query", data.get("query", data.get("rawQuery", "")))
        candidates = data.get("candidates", ()) or ()
        withdrawals = data.get("withdrawals", data.get("cert_withdrawals", ())) or ()
        return cls(
            raw_query=str(raw_query or ""),
            inquiry_id=(str(data["inquiry_id"]) if data.get("inquiry_id") else None),
            required_ampacity_a=float(
                data.get("required_ampacity_a", data.get("ampacity", 0.0)) or 0.0
            ),
            as_of=(str(data["as_of"]) if data.get("as_of") else None),
            voltage_class=(
                str(data["voltage_class"])
                if data.get("voltage_class")
                else (str(data["voltage"]) if data.get("voltage") else None)
            ),
            conductor=(str(data["conductor"]) if data.get("conductor") else None),
            context=(str(data["context"]) if data.get("context") else None),
            customer=(str(data["customer"]) if data.get("customer") else None),
            idempotency_key=(
                str(data["idempotency_key"]) if data.get("idempotency_key") else None
            ),
            candidates=tuple(candidates),
            withdrawals=tuple(withdrawals),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "inquiry_id": self.inquiry_id,
            "raw_query": self.raw_query,
            "required_ampacity_a": self.required_ampacity_a,
            "as_of": self.as_of,
            "voltage_class": self.voltage_class,
            "conductor": self.conductor,
            "context": self.context,
            "customer": self.customer,
            "idempotency_key": self.idempotency_key,
        }


@dataclass(frozen=True)
class TriageDecision:
    """Per-candidate system judgment: recognition participant or evidence only."""

    sku_id: str
    role: str
    participate_in_recognition: bool
    decision: str
    eligible: bool
    conductor_class: str
    voltage_class: str
    geometry_distance: float
    geometry_fit: float
    main_section_mm2: float
    near_wrong_substitute: bool
    reasons: tuple[str, ...]
    reason_texts: tuple[str, ...]
    violations: tuple[str, ...]
    withdrawal_ids: tuple[str, ...]
    recognition_order: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "role": self.role,
            "participate_in_recognition": self.participate_in_recognition,
            "in_recognition": self.participate_in_recognition,
            "recognition": self.participate_in_recognition,
            "decision": self.decision,
            "eligible": self.eligible,
            "conductor_class": self.conductor_class,
            "voltage_class": self.voltage_class,
            "geometry_distance": round(self.geometry_distance, 6),
            "geometry_fit": round(self.geometry_fit, 6),
            "main_section_mm2": self.main_section_mm2,
            "near_wrong_substitute": self.near_wrong_substitute,
            "reasons": list(self.reasons),
            "reason_texts": list(self.reason_texts),
            "violations": list(self.violations),
            "withdrawal_ids": list(self.withdrawal_ids),
            "recognition_order": self.recognition_order,
        }


@dataclass(frozen=True)
class InterceptionRecord:
    """A single explicit interception reason carried on the receipt."""

    candidate_id: str
    candidate_model: str
    reason_code: str
    reason: str
    category: str
    source: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "candidate_model": self.candidate_model,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "category": self.category,
            "source": self.source,
            "details": self.details,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "InterceptionRecord":
        return cls(
            candidate_id=str(data["candidate_id"]),
            candidate_model=str(data.get("candidate_model", "")),
            reason_code=str(data["reason_code"]),
            reason=str(data.get("reason", "")),
            category=str(data.get("category", "")),
            source=str(data.get("source", "")),
            details=dict(data.get("details", {})),
        )


@dataclass(frozen=True)
class SelectionResult:
    """The selection answer embedded in a procurement receipt."""

    status: str
    selected_sku_id: str | None
    ranked_matches: tuple[dict[str, Any], ...]
    recognized_entry: str
    rewrite_trace_id: str | None
    cache_fingerprint: str | None
    recognition_candidate_ids: tuple[str, ...]
    gate_status: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "selected_sku_id": self.selected_sku_id,
            "ranked_matches": list(self.ranked_matches),
            "recognized_entry": self.recognized_entry,
            "rewrite_trace_id": self.rewrite_trace_id,
            "cache_fingerprint": self.cache_fingerprint,
            "recognition_candidate_ids": list(self.recognition_candidate_ids),
            "gate_status": self.gate_status,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SelectionResult":
        return cls(
            status=str(data.get("status", STATUS_NO_SELECTION)),
            selected_sku_id=data.get("selected_sku_id"),
            ranked_matches=tuple(dict(m) for m in data.get("ranked_matches", ())),
            recognized_entry=str(data.get("recognized_entry", RECOGNIZED_ENTRY)),
            rewrite_trace_id=data.get("rewrite_trace_id"),
            cache_fingerprint=data.get("cache_fingerprint"),
            recognition_candidate_ids=tuple(data.get("recognition_candidate_ids", ())),
            gate_status=data.get("gate_status"),
        )


@dataclass
class ProcurementReceipt:
    """Persisted procurement selection receipt (the ``回执``)."""

    receipt_id: str
    inquiry_id: str
    issued_at: str
    as_of: str
    evidence_digest: str
    idempotency_key: str
    route: str
    status: str
    selected_sku_id: str | None
    classification: dict[str, Any]
    routing: dict[str, Any]
    triage: dict[str, Any]
    selection_result: SelectionResult | None
    interceptions: tuple[InterceptionRecord, ...]
    rewrite_result: dict[str, Any] | None = None
    journal_trace_id: str | None = None
    issuance_seq: int | None = None
    reused: bool = False
    schema_version: str = RECEIPT_SCHEMA_VERSION
    diagnostics: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        selection = self.selection_result.to_dict() if self.selection_result else None
        interceptions = [item.to_dict() for item in self.interceptions]
        return {
            "schema_version": self.schema_version,
            "receipt_type": "PROCUREMENT_SELECTION_RECEIPT",
            "receipt_id": self.receipt_id,
            "inquiry_id": self.inquiry_id,
            "issued_at": self.issued_at,
            "as_of": self.as_of,
            "evidence_digest": self.evidence_digest,
            "idempotency_key": self.idempotency_key,
            "route": self.route,
            "status": self.status,
            "selected_sku_id": self.selected_sku_id,
            "reused": self.reused,
            "issuance_seq": self.issuance_seq,
            "journal_trace_id": self.journal_trace_id,
            "classification": self.classification,
            "routing": self.routing,
            "triage": self.triage,
            # ``selection_result`` is the canonical key; ``selection`` is an alias
            # so callers using either vocabulary can read the 选型结果.
            "selection_result": selection,
            "selection": selection,
            "interceptions": interceptions,
            "interception_records": interceptions,
            "rewrite_result": self.rewrite_result,
            "diagnostics": list(self.diagnostics),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ProcurementReceipt":
        sel_raw = data.get("selection_result") or data.get("selection")
        selection = SelectionResult.from_dict(sel_raw) if sel_raw else None
        interceptions = tuple(
            InterceptionRecord.from_dict(item)
            for item in data.get("interceptions", data.get("interception_records", ()))
        )
        return cls(
            receipt_id=str(data["receipt_id"]),
            inquiry_id=str(data.get("inquiry_id", "")),
            issued_at=str(data.get("issued_at", "")),
            as_of=str(data.get("as_of", "")),
            evidence_digest=str(data.get("evidence_digest", "")),
            idempotency_key=str(data.get("idempotency_key", "")),
            route=str(data.get("route", "")),
            status=str(data.get("status", STATUS_NO_SELECTION)),
            selected_sku_id=data.get("selected_sku_id"),
            classification=dict(data.get("classification", {})),
            routing=dict(data.get("routing", {})),
            triage=dict(data.get("triage", {})),
            selection_result=selection,
            interceptions=interceptions,
            rewrite_result=data.get("rewrite_result"),
            journal_trace_id=data.get("journal_trace_id"),
            issuance_seq=data.get("issuance_seq"),
            reused=bool(data.get("reused", False)),
            schema_version=str(data.get("schema_version", RECEIPT_SCHEMA_VERSION)),
            diagnostics=tuple(data.get("diagnostics", ())),
        )

    # Convenience mapping-style access so callers can treat a receipt like the
    # JSON dict returned by the HTTP/CLI layers (``receipt["selected_sku_id"]``).
    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)

    def __contains__(self, key: object) -> bool:
        return key in self.to_dict()
