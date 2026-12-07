"""SQLite WAL edition ledger with half-open window overlap guard and optimistic lock."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from ..core.cable_store import (
    EditionOverlapError,
    StaleVersionError,
    WalDatabase,
    atomic_write_json,
    compute_config_hash,
    utc_now_iso,
)
from .contracts import DictionaryEdition


def parse_iso_utc(ts: str) -> datetime:
    """Parse ISO-8601 timestamp string into timezone-aware UTC datetime."""
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def intervals_overlap(
    start_a: str,
    end_a: str | None,
    start_b: str,
    end_b: str | None,
) -> bool:
    """Check overlap of half-open intervals [start, end) where None means +infinity.

    Adjacent windows [t0, t1) and [t1, t2) share only boundary t1 and do NOT overlap.
    """
    sa = parse_iso_utc(start_a)
    sb = parse_iso_utc(start_b)
    ea = parse_iso_utc(end_a) if end_a else datetime.max.replace(tzinfo=timezone.utc)
    eb = parse_iso_utc(end_b) if end_b else datetime.max.replace(tzinfo=timezone.utc)
    if ea <= sa or eb <= sb:
        raise EditionOverlapError(
            "Invalid half-open effective window: effective_to must exceed effective_from",
            details={"start_a": start_a, "end_a": end_a, "start_b": start_b, "end_b": end_b},
        )
    return sa < eb and sb < ea


class EditionLedgerStore:
    """WAL-protected dictionary edition ledger enforcing  and ."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir)
        self.db = WalDatabase(self.state_dir / "cable_editions.sqlite3")
        self.snapshot_path = self.state_dir / "active_edition.json"
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        with self.db.begin_immediate() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS edition_meta (
                    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                    ledger_version INTEGER NOT NULL,
                    active_edition_id TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dictionary_editions (
                    edition_id TEXT PRIMARY KEY,
                    ledger_version INTEGER NOT NULL,
                    effective_from TEXT NOT NULL,
                    effective_to TEXT,
                    config_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    rules_json TEXT NOT NULL,
                    gate_overrides_json TEXT NOT NULL,
                    scorer_overrides_json TEXT NOT NULL,
                    created_utc TEXT NOT NULL,
                    parent_edition_id TEXT
                )
                """
            )
            meta = conn.execute("SELECT ledger_version FROM edition_meta WHERE singleton_id = 1").fetchone()
            if meta is None:
                conn.execute(
                    "INSERT INTO edition_meta (singleton_id, ledger_version, active_edition_id) VALUES (1, 0, NULL)"
                )

    def _row_to_edition(self, row: Any) -> DictionaryEdition:
        return DictionaryEdition(
            edition_id=str(row["edition_id"]),
            ledger_version=int(row["ledger_version"]),
            effective_from=str(row["effective_from"]),
            effective_to=str(row["effective_to"]) if row["effective_to"] is not None else None,
            config_hash=str(row["config_hash"]),
            status=str(row["status"]),
            rules_payload=json.loads(str(row["rules_json"])),
            gate_overrides=json.loads(str(row["gate_overrides_json"])),
            scorer_overrides=json.loads(str(row["scorer_overrides_json"])),
            created_utc=str(row["created_utc"]),
            parent_edition_id=str(row["parent_edition_id"]) if row["parent_edition_id"] else None,
        )

    def get_state(self) -> tuple[int, DictionaryEdition | None]:
        with self.db.read_only() as conn:
            meta = conn.execute(
                "SELECT ledger_version, active_edition_id FROM edition_meta WHERE singleton_id = 1"
            ).fetchone()
            if not meta:
                return 0, None
            ver = int(meta["ledger_version"])
            active_id = meta["active_edition_id"]
            if not active_id:
                return ver, None
            row = conn.execute(
                "SELECT * FROM dictionary_editions WHERE edition_id = ?",
                (active_id,),
            ).fetchone()
            return ver, (self._row_to_edition(row) if row else None)

    def list_editions(self) -> list[DictionaryEdition]:
        with self.db.read_only() as conn:
            rows = conn.execute(
                "SELECT * FROM dictionary_editions ORDER BY ledger_version ASC, created_utc ASC"
            ).fetchall()
        return [self._row_to_edition(r) for r in rows]

    def commit_edition(
        self,
        *,
        edition_id: str,
        expected_version: int,
        effective_from: str,
        effective_to: str | None,
        rules_payload: Sequence[dict[str, Any]],
        gate_overrides: dict[str, Any] | None = None,
        scorer_overrides: dict[str, Any] | None = None,
        auto_close_previous: bool = False,
    ) -> tuple[DictionaryEdition, str | None, int]:
        """Atomically deploy a new dictionary edition under BEGIN IMMEDIATE optimistic lock."""
        gate_ov = dict(gate_overrides or {})
        scorer_ov = dict(scorer_overrides or {})
        rules_list = [dict(r) for r in rules_payload]
        cfg_hash = compute_config_hash(
            {
                "edition_id": edition_id,
                "rules": rules_list,
                "gate_overrides": gate_ov,
                "scorer_overrides": scorer_ov,
            }
        )
        created_utc = utc_now_iso()

        with self.db.begin_immediate() as conn:
            meta = conn.execute(
                "SELECT ledger_version, active_edition_id FROM edition_meta WHERE singleton_id = 1"
            ).fetchone()
            current_ver = int(meta["ledger_version"])
            prev_active_id = str(meta["active_edition_id"]) if meta["active_edition_id"] else None

            if current_ver != expected_version:
                raise StaleVersionError(
                    f"Optimistic lock conflict: expected ledger_version={expected_version}, actual={current_ver}",
                    details={
                        "expected_version": expected_version,
                        "actual_version": current_ver,
                        "active_edition_id": prev_active_id,
                    },
                )

            existing_active = conn.execute(
                "SELECT * FROM dictionary_editions WHERE status = 'ACTIVE'"
            ).fetchall()

            for row in existing_active:
                row_id = str(row["edition_id"])
                if auto_close_previous and row_id == prev_active_id:
                    row_start = parse_iso_utc(str(row["effective_from"]))
                    new_start = parse_iso_utc(effective_from)
                    if new_start <= row_start:
                        raise EditionOverlapError(
                            f"New edition {edition_id} start {effective_from} overlaps previous active {row_id}",
                            details={"conflicting_edition_id": row_id, "existing_from": str(row["effective_from"])},
                        )
                    conn.execute(
                        "UPDATE dictionary_editions SET effective_to = ?, status = 'SUPERSEDED' WHERE edition_id = ?",
                        (effective_from, row_id),
                    )
                    continue

                if intervals_overlap(
                    str(row["effective_from"]),
                    str(row["effective_to"]) if row["effective_to"] is not None else None,
                    effective_from,
                    effective_to,
                ):
                    raise EditionOverlapError(
                        f"Edition window [{effective_from}, {effective_to}) overlaps active edition {row_id}",
                        details={
                            "conflicting_edition_id": row_id,
                            "existing_window": [row["effective_from"], row["effective_to"]],
                            "requested_window": [effective_from, effective_to],
                        },
                    )

            new_ver = current_ver + 1
            conn.execute(
                """
                INSERT INTO dictionary_editions (
                    edition_id, ledger_version, effective_from, effective_to,
                    config_hash, status, rules_json, gate_overrides_json,
                    scorer_overrides_json, created_utc, parent_edition_id
                ) VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?)
                """,
                (
                    edition_id,
                    new_ver,
                    effective_from,
                    effective_to,
                    cfg_hash,
                    json.dumps(rules_list, sort_keys=True, ensure_ascii=False),
                    json.dumps(gate_ov, sort_keys=True, ensure_ascii=False),
                    json.dumps(scorer_ov, sort_keys=True, ensure_ascii=False),
                    created_utc,
                    prev_active_id,
                ),
            )
            conn.execute(
                "UPDATE edition_meta SET ledger_version = ?, active_edition_id = ? WHERE singleton_id = 1",
                (new_ver, edition_id),
            )

        edition = DictionaryEdition(
            edition_id=edition_id,
            ledger_version=new_ver,
            effective_from=effective_from,
            effective_to=effective_to,
            config_hash=cfg_hash,
            status="ACTIVE",
            rules_payload=rules_list,
            gate_overrides=gate_ov,
            scorer_overrides=scorer_ov,
            created_utc=created_utc,
            parent_edition_id=prev_active_id,
        )
        atomic_write_json(self.snapshot_path, edition.to_dict())
        return edition, prev_active_id, current_ver

    def rollback_to_edition(
        self,
        *,
        target_edition_id: str,
        expected_version: int,
    ) -> tuple[DictionaryEdition, str | None, int]:
        """Atomically reactivate a prior edition under optimistic lock."""
        with self.db.begin_immediate() as conn:
            meta = conn.execute(
                "SELECT ledger_version, active_edition_id FROM edition_meta WHERE singleton_id = 1"
            ).fetchone()
            current_ver = int(meta["ledger_version"])
            prev_active_id = str(meta["active_edition_id"]) if meta["active_edition_id"] else None
            if current_ver != expected_version:
                raise StaleVersionError(
                    f"Optimistic lock conflict on rollback: expected={expected_version}, actual={current_ver}",
                    details={"expected_version": expected_version, "actual_version": current_ver},
                )
            target_row = conn.execute(
                "SELECT * FROM dictionary_editions WHERE edition_id = ?",
                (target_edition_id,),
            ).fetchone()
            if target_row is None:
                raise StaleVersionError(
                    f"Target edition not found for rollback: {target_edition_id}",
                    details={"target_edition_id": target_edition_id},
                )
            new_ver = current_ver + 1
            conn.execute(
                "UPDATE dictionary_editions SET status = 'ROLLED_BACK' WHERE status = 'ACTIVE'"
            )
            conn.execute(
                "UPDATE dictionary_editions SET status = 'ACTIVE', ledger_version = ? WHERE edition_id = ?",
                (new_ver, target_edition_id),
            )
            conn.execute(
                "UPDATE edition_meta SET ledger_version = ?, active_edition_id = ? WHERE singleton_id = 1",
                (new_ver, target_edition_id),
            )
            updated_row = conn.execute(
                "SELECT * FROM dictionary_editions WHERE edition_id = ?",
                (target_edition_id,),
            ).fetchone()

        edition = self._row_to_edition(updated_row)
        atomic_write_json(self.snapshot_path, edition.to_dict())
        return edition, prev_active_id, current_ver
