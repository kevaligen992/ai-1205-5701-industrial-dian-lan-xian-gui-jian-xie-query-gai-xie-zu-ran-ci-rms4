"""SQLite WAL persistence for certificate withdrawals and idempotent receipts.

Two ledgers live in ``procurement_receipt.sqlite3`` inside the runtime state
directory (same WAL primitives as M6/M7):

* ``cert_withdrawals`` -- late-arriving LSZH/armor proof withdrawal records;
* ``procurement_receipts`` -- one row per unique ``receipt_key``
  (``inquiry_id + evidence_digest``), holding the full receipt JSON snapshot;
* ``receipt_issuances`` -- append-only issuance records.  A retried inquiry
  with unchanged evidence only bumps ``reuse_count`` on the original receipt;
  it never inserts another issuance row.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from ..core.cable_store import WalDatabase, utc_now_iso
from .contracts import CertWithdrawal, ProcurementReceipt


class ProcurementStore:
    """Thread-safe WAL store for procurement receipts and cert withdrawals."""

    def __init__(self, state_dir: Path | str) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db = WalDatabase(self.state_dir / "procurement_receipt.sqlite3")
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        with self.db.begin_immediate() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS cert_withdrawals (
                    withdrawal_id TEXT PRIMARY KEY,
                    sku_id TEXT NOT NULL,
                    attribute TEXT NOT NULL,
                    effective_from TEXT NOT NULL,
                    effective_to TEXT,
                    reason TEXT NOT NULL DEFAULT '',
                    received_at TEXT,
                    source TEXT NOT NULL DEFAULT 'registry',
                    payload_json TEXT NOT NULL,
                    created_utc TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS procurement_receipts (
                    receipt_key TEXT PRIMARY KEY,
                    receipt_id TEXT NOT NULL UNIQUE,
                    inquiry_id TEXT,
                    evidence_digest TEXT NOT NULL,
                    route TEXT NOT NULL,
                    status TEXT NOT NULL,
                    selected_sku_id TEXT,
                    receipt_json TEXT NOT NULL,
                    created_utc TEXT NOT NULL,
                    reuse_count INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS receipt_issuances (
                    seq_no INTEGER PRIMARY KEY AUTOINCREMENT,
                    receipt_id TEXT NOT NULL,
                    inquiry_id TEXT,
                    receipt_key TEXT NOT NULL,
                    evidence_digest TEXT NOT NULL,
                    journal_trace_id TEXT,
                    issued_utc TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_receipts_inquiry "
                "ON procurement_receipts(inquiry_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_issuances_inquiry "
                "ON receipt_issuances(inquiry_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_withdrawals_sku "
                "ON cert_withdrawals(sku_id)"
            )

    # -- certificate withdrawals -------------------------------------------

    def upsert_withdrawal(self, record: CertWithdrawal) -> CertWithdrawal:
        created = utc_now_iso()
        payload = json.dumps(record.to_dict(), ensure_ascii=False, sort_keys=True)
        with self.db.begin_immediate() as conn:
            conn.execute(
                """
                INSERT INTO cert_withdrawals (
                    withdrawal_id, sku_id, attribute, effective_from, effective_to,
                    reason, received_at, source, payload_json, created_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(withdrawal_id) DO UPDATE SET
                    sku_id=excluded.sku_id,
                    attribute=excluded.attribute,
                    effective_from=excluded.effective_from,
                    effective_to=excluded.effective_to,
                    reason=excluded.reason,
                    received_at=excluded.received_at,
                    source=excluded.source,
                    payload_json=excluded.payload_json
                """,
                (
                    record.withdrawal_id,
                    record.sku_id,
                    record.attribute,
                    record.effective_from,
                    record.effective_to,
                    record.reason,
                    record.received_at,
                    record.source,
                    payload,
                    created,
                ),
            )
        return record

    def list_withdrawals(self) -> list[CertWithdrawal]:
        with self.db.read_only() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM cert_withdrawals ORDER BY withdrawal_id ASC"
            ).fetchall()
        return [CertWithdrawal.from_mapping(json.loads(str(r["payload_json"]))) for r in rows]

    # -- receipts ------------------------------------------------------------

    def save_receipt_issuance(
        self,
        receipt: ProcurementReceipt,
        *,
        journal_trace_id: str | None,
    ) -> int:
        """Insert the receipt snapshot and one issuance row atomically.

        Returns the new issuance sequence number.  Raises
        ``sqlite3.IntegrityError`` when the receipt key already exists (a
        concurrent/retry race); callers should then reload via
        :meth:`get_receipt_by_key`.
        """
        receipt_json = json.dumps(receipt.to_dict(), ensure_ascii=False, sort_keys=True)
        with self.db.begin_immediate() as conn:
            cur = conn.execute(
                """
                INSERT INTO procurement_receipts (
                    receipt_key, receipt_id, inquiry_id, evidence_digest, route,
                    status, selected_sku_id, receipt_json, created_utc, reuse_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    receipt.idempotency_key,
                    receipt.receipt_id,
                    receipt.inquiry_id,
                    receipt.evidence_digest,
                    receipt.route,
                    receipt.status,
                    receipt.selected_sku_id,
                    receipt_json,
                    receipt.issued_at,
                ),
            )
            _ = cur
            cur2 = conn.execute(
                """
                INSERT INTO receipt_issuances (
                    receipt_id, inquiry_id, receipt_key, evidence_digest,
                    journal_trace_id, issued_utc
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt.receipt_id,
                    receipt.inquiry_id,
                    receipt.idempotency_key,
                    receipt.evidence_digest,
                    journal_trace_id,
                    receipt.issued_at,
                ),
            )
            return int(cur2.lastrowid or 0)

    def bump_reuse_count(self, receipt_key: str) -> int:
        with self.db.begin_immediate() as conn:
            conn.execute(
                "UPDATE procurement_receipts SET reuse_count = reuse_count + 1 "
                "WHERE receipt_key = ?",
                (receipt_key,),
            )
            row = conn.execute(
                "SELECT reuse_count FROM procurement_receipts WHERE receipt_key = ?",
                (receipt_key,),
            ).fetchone()
        return int(row["reuse_count"]) if row else 0

    @staticmethod
    def _row_to_receipt(row: sqlite3.Row) -> ProcurementReceipt:
        return ProcurementReceipt.from_dict(json.loads(str(row["receipt_json"])))

    def get_receipt_by_key(self, receipt_key: str) -> ProcurementReceipt | None:
        with self.db.read_only() as conn:
            row = conn.execute(
                "SELECT receipt_json FROM procurement_receipts WHERE receipt_key = ?",
                (receipt_key,),
            ).fetchone()
        return self._row_to_receipt(row) if row else None

    def get_receipt_by_id(self, receipt_id: str) -> ProcurementReceipt | None:
        with self.db.read_only() as conn:
            row = conn.execute(
                "SELECT receipt_json FROM procurement_receipts WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
        return self._row_to_receipt(row) if row else None

    def get_latest_receipt_by_inquiry(self, inquiry_id: str) -> ProcurementReceipt | None:
        with self.db.read_only() as conn:
            row = conn.execute(
                "SELECT receipt_json FROM procurement_receipts WHERE inquiry_id = ? "
                "ORDER BY rowid DESC LIMIT 1",
                (inquiry_id,),
            ).fetchone()
        return self._row_to_receipt(row) if row else None

    def list_receipts(self, inquiry_id: str | None = None, limit: int = 100) -> list[ProcurementReceipt]:
        with self.db.read_only() as conn:
            if inquiry_id is None:
                rows = conn.execute(
                    "SELECT receipt_json FROM procurement_receipts ORDER BY rowid DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT receipt_json FROM procurement_receipts WHERE inquiry_id = ? "
                    "ORDER BY rowid DESC LIMIT ?",
                    (inquiry_id, int(limit)),
                ).fetchall()
        return [self._row_to_receipt(r) for r in rows]

    def issuance_count(self, inquiry_id: str | None = None) -> int:
        with self.db.read_only() as conn:
            if inquiry_id is None:
                row = conn.execute("SELECT COUNT(*) AS n FROM receipt_issuances").fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM receipt_issuances WHERE inquiry_id = ?",
                    (inquiry_id,),
                ).fetchone()
        return int(row["n"]) if row else 0

    def list_issuances(self, inquiry_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self.db.read_only() as conn:
            if inquiry_id is None:
                rows = conn.execute(
                    "SELECT * FROM receipt_issuances ORDER BY seq_no ASC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM receipt_issuances WHERE inquiry_id = ? "
                    "ORDER BY seq_no ASC LIMIT ?",
                    (inquiry_id, int(limit)),
                ).fetchall()
        return [dict(r) for r in rows]
