"""Convenience re-export module for the M8 procurement receipt contracts/service.

Canonical implementation lives in :mod:`cable_gauge_query.procurement_receipt`;
this module lets callers use the ``...procurement_receipt.receipt`` vocabulary.
"""

from .contracts import (  # noqa: F401
    CertWithdrawal,
    InterceptionRecord,
    ProcurementInquiry,
    ProcurementReceipt,
    ProcurementReceiptError,
    ProcurementReceiptNotFoundError,
    SelectionResult,
    TriageDecision,
)
from .service import (  # noqa: F401
    ProcurementReceiptService,
    ProcurementIntakeService,
    ProcurementService,
    ReceiptService,
)
from .store import ProcurementStore  # noqa: F401
from .triage import TriageReport, triage_candidates  # noqa: F401
