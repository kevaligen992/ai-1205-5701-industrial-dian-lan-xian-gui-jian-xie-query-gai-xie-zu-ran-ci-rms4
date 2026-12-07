"""Public service facade for M7 (cable_trace_journal)."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from ..core.cable_store import resolve_state_dir
from .contracts import LineageVerificationReport, TraceRecord
from .journal_writer import JournalStore, compute_cache_fingerprint


class CableTraceJournalService:
    """Append-only WAL trace logger and cache lineage verifier."""

    def __init__(
        self,
        state_dir: Path | str | None = None,
        code_version: str = "cable-gauge-query/0.1.0",
    ) -> None:
        self.state_dir = resolve_state_dir(state_dir)
        self.code_version = code_version
        self._store = JournalStore(self.state_dir)

    def build_fingerprint(
        self,
        *,
        edition_id: str,
        config_hash: str,
        upstream_payload: Any,
    ) -> tuple[str, str]:
        """Compute upstream_digest and composite cache_fingerprint."""
        upstream_digest = hashlib.sha256(repr(upstream_payload).encode("utf-8")).hexdigest()[:16]
        fp = compute_cache_fingerprint(
            code_version=self.code_version,
            edition_id=edition_id,
            config_hash=config_hash,
            upstream_digest=upstream_digest,
        )
        return upstream_digest, fp

    def record_event(
        self,
        *,
        trace_id: str,
        event_type: str,
        edition_id: str,
        config_hash: str,
        upstream_digest: str,
        summary: dict[str, Any],
    ) -> TraceRecord:
        return self._store.append_record(
            trace_id=trace_id,
            event_type=event_type,
            edition_id=edition_id,
            config_hash=config_hash,
            code_version=self.code_version,
            upstream_digest=upstream_digest,
            summary=summary,
        )

    def list_traces(self, limit: int = 50) -> list[TraceRecord]:
        return self._store.list_records(limit=limit)

    def verify_lineage(self) -> LineageVerificationReport:
        return self._store.verify_chain()

    def assert_fresh(self, expected_fingerprint: str, actual_fingerprint: str) -> None:
        self._store.assert_fresh_fingerprint(
            expected_fingerprint=expected_fingerprint,
            actual_fingerprint=actual_fingerprint,
        )
