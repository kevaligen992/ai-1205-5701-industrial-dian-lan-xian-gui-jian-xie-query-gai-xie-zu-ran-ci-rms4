"""M8: Procurement inquiry receipt, candidate recognition triage, and cert governance.

Public entry points:

* :class:`ProcurementReceiptService` -- submit/retry inquiries, fetch receipts,
  register certificate withdrawals.
* :class:`ProcurementReceipt` / :class:`SelectionResult` /
  :class:`InterceptionRecord` / :class:`TriageDecision` / :class:`CertWithdrawal`
  -- receipt contracts.
* :func:`triage_candidates` -- pure candidate recognition/evidence partition.
"""

from .contracts import (
    ATTRIBUTE_ARMORED,
    ATTRIBUTE_HALOGEN_FREE,
    CERT_ATTRIBUTES,
    RECEIPT_SCHEMA_VERSION,
    REASON_ALUMINUM_CANDIDATE,
    REASON_CERT_WITHDRAWN_ARMOR,
    REASON_CERT_WITHDRAWN_HALOGEN_FREE,
    REASON_INQUIRY_ALUMINUM,
    REASON_INQUIRY_INVALID,
    REASON_INQUIRY_LOW_VOLTAGE,
    REASON_LOW_VOLTAGE_CANDIDATE,
    REASON_NEAR_WRONG_DEFERRED,
    REASON_OOD_REJECTED,
    REASON_RECEIPT_NOT_FOUND,
    REASON_SAFETY_DOWNGRADE,
    REASON_SPEC_MISMATCH,
    RECOGNIZED_ENTRY,
    ROLE_INTERCEPTION_ONLY,
    ROLE_RECOGNITION,
    ROUTE_ALUMINUM_INQUIRY,
    ROUTE_HV_CU_FLAME_REWRITE,
    ROUTE_HV_CU_REWRITE,
    ROUTE_LOW_VOLTAGE_INQUIRY,
    STATUS_INTERCEPTED,
    STATUS_NO_SELECTION,
    STATUS_SELECTED,
    CertWithdrawal,
    InterceptionRecord,
    ProcurementInquiry,
    ProcurementReceipt,
    ProcurementReceiptError,
    ProcurementReceiptNotFoundError,
    ProcurementInquiryError,
    SelectionResult,
    TriageDecision,
)
from .service import (
    ProcurementIntakeService,
    ProcurementReceiptService,
    ProcurementService,
    ReceiptService,
    canonical_json,
    sku_evidence_dict,
)
from .store import ProcurementStore
from .triage import (
    DEFAULT_TRIAGE_CONFIG,
    TriageReport,
    classify_conductor,
    extract_query_voltage,
    parse_voltage_rating_kv,
    triage_candidates,
    withdrawal_is_effective,
)

__all__ = [
    # service / store
    "ProcurementReceiptService",
    "ProcurementIntakeService",
    "ProcurementService",
    "ReceiptService",
    "ProcurementStore",
    "canonical_json",
    "sku_evidence_dict",
    # contracts
    "ProcurementReceipt",
    "ProcurementInquiry",
    "SelectionResult",
    "InterceptionRecord",
    "TriageDecision",
    "CertWithdrawal",
    "ProcurementReceiptError",
    "ProcurementInquiryError",
    "ProcurementReceiptNotFoundError",
    "TriageReport",
    # triage
    "triage_candidates",
    "classify_conductor",
    "extract_query_voltage",
    "parse_voltage_rating_kv",
    "withdrawal_is_effective",
    "DEFAULT_TRIAGE_CONFIG",
    # constants
    "RECEIPT_SCHEMA_VERSION",
    "RECOGNIZED_ENTRY",
    "CERT_ATTRIBUTES",
    "ATTRIBUTE_HALOGEN_FREE",
    "ATTRIBUTE_ARMORED",
    "ROLE_RECOGNITION",
    "ROLE_INTERCEPTION_ONLY",
    "ROUTE_HV_CU_FLAME_REWRITE",
    "ROUTE_HV_CU_REWRITE",
    "ROUTE_LOW_VOLTAGE_INQUIRY",
    "ROUTE_ALUMINUM_INQUIRY",
    "STATUS_SELECTED",
    "STATUS_NO_SELECTION",
    "STATUS_INTERCEPTED",
    "REASON_LOW_VOLTAGE_CANDIDATE",
    "REASON_ALUMINUM_CANDIDATE",
    "REASON_CERT_WITHDRAWN_HALOGEN_FREE",
    "REASON_CERT_WITHDRAWN_ARMOR",
    "REASON_NEAR_WRONG_DEFERRED",
    "REASON_SPEC_MISMATCH",
    "REASON_SAFETY_DOWNGRADE",
    "REASON_OOD_REJECTED",
    "REASON_INQUIRY_LOW_VOLTAGE",
    "REASON_INQUIRY_ALUMINUM",
    "REASON_INQUIRY_INVALID",
    "REASON_RECEIPT_NOT_FOUND",
]
