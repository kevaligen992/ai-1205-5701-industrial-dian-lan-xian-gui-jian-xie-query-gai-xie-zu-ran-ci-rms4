"""Explicit data contracts for M7 (cable_trace_journal)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class TraceRecord:
    """Immutable hash-chained trace journal entry persisted in SQLite WAL."""

    seq_no: int
    trace_id: str
    event_type: str
    edition_id: str
    config_hash: str
    code_version: str
    upstream_digest: str
    cache_fingerprint: str
    prev_entry_hash: str
    entry_hash: str
    created_utc: str
    summary: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq_no": self.seq_no,
            "trace_id": self.trace_id,
            "event_type": self.event_type,
            "edition_id": self.edition_id,
            "config_hash": self.config_hash,
            "code_version": self.code_version,
            "upstream_digest": self.upstream_digest,
            "cache_fingerprint": self.cache_fingerprint,
            "prev_entry_hash": self.prev_entry_hash,
            "entry_hash": self.entry_hash,
            "created_utc": self.created_utc,
            "summary": self.summary,
        }


@dataclass(frozen=True)
class LineageVerificationReport:
    """Result of verifying hash-chain continuity and cache-key consistency."""

    valid: bool
    total_records: int
    broken_links: tuple[str, ...]
    stale_cache_warnings: tuple[str, ...]
    latest_edition_id: str | None
    latest_config_hash: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "total_records": self.total_records,
            "broken_links": list(self.broken_links),
            "stale_cache_warnings": list(self.stale_cache_warnings),
            "latest_edition_id": self.latest_edition_id,
            "latest_config_hash": self.latest_config_hash,
        }
