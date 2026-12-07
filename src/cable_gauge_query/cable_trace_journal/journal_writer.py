"""SQLite WAL hash-chained trace writer and cache-lineage verifier."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from ..core.cable_store import CacheStaleError, WalDatabase, atomic_write_json, utc_now_iso
from .contracts import LineageVerificationReport, TraceRecord

_GENESIS_HASH = "0" * 64


def compute_cache_fingerprint(
    *,
    code_version: str,
    edition_id: str,
    config_hash: str,
    upstream_digest: str,
) -> str:
    """Compute composite cache invalidation key covering code, edition, config, and upstream."""
    raw = f"{code_version}|{edition_id}|{config_hash}|{upstream_digest}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def compute_entry_hash(
    *,
    seq_no: int,
    trace_id: str,
    event_type: str,
    cache_fingerprint: str,
    prev_entry_hash: str,
    summary_json: str,
) -> str:
    """Compute deterministic SHA-256 chain hash for tamper detection."""
    payload = f"{seq_no}|{trace_id}|{event_type}|{cache_fingerprint}|{prev_entry_hash}|{summary_json}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class JournalStore:
    """WAL-backed append-only trace store with atomic manifest export."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir)
        self.db = WalDatabase(self.state_dir / "cable_journal.sqlite3")
        self.manifest_path = self.state_dir / "journal_manifest.json"
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        with self.db.begin_immediate() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS cable_traces (
                    seq_no INTEGER PRIMARY KEY AUTOINCREMENT,
                    trace_id TEXT NOT NULL UNIQUE,
                    event_type TEXT NOT NULL,
                    edition_id TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    code_version TEXT NOT NULL,
                    upstream_digest TEXT NOT NULL,
                    cache_fingerprint TEXT NOT NULL,
                    prev_entry_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL,
                    created_utc TEXT NOT NULL,
                    summary_json TEXT NOT NULL
                )
                """
            )

    def append_record(
        self,
        *,
        trace_id: str,
        event_type: str,
        edition_id: str,
        config_hash: str,
        code_version: str,
        upstream_digest: str,
        summary: dict[str, Any],
    ) -> TraceRecord:
        created_utc = utc_now_iso()
        fingerprint = compute_cache_fingerprint(
            code_version=code_version,
            edition_id=edition_id,
            config_hash=config_hash,
            upstream_digest=upstream_digest,
        )
        summary_json = json.dumps(summary, sort_keys=True, ensure_ascii=False, separators=(",", ":"))

        with self.db.begin_immediate() as conn:
            row = conn.execute(
                "SELECT seq_no, entry_hash FROM cable_traces ORDER BY seq_no DESC LIMIT 1"
            ).fetchone()
            next_seq = (int(row["seq_no"]) + 1) if row else 1
            prev_hash = str(row["entry_hash"]) if row else _GENESIS_HASH
            entry_hash = compute_entry_hash(
                seq_no=next_seq,
                trace_id=trace_id,
                event_type=event_type,
                cache_fingerprint=fingerprint,
                prev_entry_hash=prev_hash,
                summary_json=summary_json,
            )
            conn.execute(
                """
                INSERT INTO cable_traces (
                    seq_no, trace_id, event_type, edition_id, config_hash,
                    code_version, upstream_digest, cache_fingerprint,
                    prev_entry_hash, entry_hash, created_utc, summary_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    next_seq,
                    trace_id,
                    event_type,
                    edition_id,
                    config_hash,
                    code_version,
                    upstream_digest,
                    fingerprint,
                    prev_hash,
                    entry_hash,
                    created_utc,
                    summary_json,
                ),
            )

        rec = TraceRecord(
            seq_no=next_seq,
            trace_id=trace_id,
            event_type=event_type,
            edition_id=edition_id,
            config_hash=config_hash,
            code_version=code_version,
            upstream_digest=upstream_digest,
            cache_fingerprint=fingerprint,
            prev_entry_hash=prev_hash,
            entry_hash=entry_hash,
            created_utc=created_utc,
            summary=summary,
        )
        atomic_write_json(
            self.manifest_path,
            {
                "latest_seq_no": rec.seq_no,
                "latest_trace_id": rec.trace_id,
                "latest_edition_id": rec.edition_id,
                "latest_config_hash": rec.config_hash,
                "latest_entry_hash": rec.entry_hash,
            },
        )
        return rec

    def list_records(self, limit: int = 50) -> list[TraceRecord]:
        with self.db.read_only() as conn:
            rows = conn.execute(
                "SELECT * FROM cable_traces ORDER BY seq_no ASC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            TraceRecord(
                seq_no=int(r["seq_no"]),
                trace_id=str(r["trace_id"]),
                event_type=str(r["event_type"]),
                edition_id=str(r["edition_id"]),
                config_hash=str(r["config_hash"]),
                code_version=str(r["code_version"]),
                upstream_digest=str(r["upstream_digest"]),
                cache_fingerprint=str(r["cache_fingerprint"]),
                prev_entry_hash=str(r["prev_entry_hash"]),
                entry_hash=str(r["entry_hash"]),
                created_utc=str(r["created_utc"]),
                summary=json.loads(str(r["summary_json"])),
            )
            for r in rows
        ]

    def verify_chain(self) -> LineageVerificationReport:
        records = self.list_records(limit=10000)
        broken: list[str] = []
        stale_warnings: list[str] = []
        expected_prev = _GENESIS_HASH
        active_edition: str | None = None
        active_hash: str | None = None

        for rec in records:
            if rec.prev_entry_hash != expected_prev:
                broken.append(f"seq={rec.seq_no}:prev_hash_mismatch")
            summary_json = json.dumps(
                rec.summary, sort_keys=True, ensure_ascii=False, separators=(",", ":")
            )
            recomputed = compute_entry_hash(
                seq_no=rec.seq_no,
                trace_id=rec.trace_id,
                event_type=rec.event_type,
                cache_fingerprint=rec.cache_fingerprint,
                prev_entry_hash=rec.prev_entry_hash,
                summary_json=summary_json,
            )
            if recomputed != rec.entry_hash:
                broken.append(f"seq={rec.seq_no}:entry_hash_tampered")
            expected_prev = rec.entry_hash

            if rec.event_type in {"DICT_DEPLOY", "DICT_ROLLBACK"}:
                active_edition = rec.edition_id
                active_hash = rec.config_hash
            elif rec.event_type == "QUERY_REWRITE" and active_edition is not None:
                if rec.edition_id != active_edition or rec.config_hash != active_hash:
                    stale_warnings.append(
                        f"trace={rec.trace_id}:used=({rec.edition_id},{rec.config_hash})!=active=({active_edition},{active_hash})"
                    )

        return LineageVerificationReport(
            valid=(len(broken) == 0),
            total_records=len(records),
            broken_links=tuple(broken),
            stale_cache_warnings=tuple(stale_warnings),
            latest_edition_id=active_edition or (records[-1].edition_id if records else None),
            latest_config_hash=active_hash or (records[-1].config_hash if records else None),
        )

    @staticmethod
    def assert_fresh_fingerprint(
        *,
        expected_fingerprint: str,
        actual_fingerprint: str,
    ) -> None:
        """Raise CacheStaleError when upstream config/edition fingerprint changed."""
        if expected_fingerprint != actual_fingerprint:
            raise CacheStaleError(
                "Downstream cache fingerprint mismatch after upstream change",
                details={
                    "expected_fingerprint": expected_fingerprint,
                    "actual_fingerprint": actual_fingerprint,
                },
            )
