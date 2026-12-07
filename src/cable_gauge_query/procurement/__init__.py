"""Alias package for the procurement receipt subsystem.

The canonical implementation lives in :mod:`cable_gauge_query.procurement_receipt`;
this package re-exports the same public API so callers can use the shorter
``cable_gauge_query.procurement`` vocabulary.
"""

from ..procurement_receipt import *  # noqa: F401,F403
from ..procurement_receipt import (  # noqa: F401
    ProcurementReceipt,
    ProcurementReceiptService,
    ProcurementInquiry,
    CertWithdrawal,
    InterceptionRecord,
    SelectionResult,
    TriageDecision,
    triage_candidates,
)
from ..procurement_receipt.service import (  # noqa: F401
    ProcurementIntakeService,
    ProcurementService,
    ReceiptService,
)
