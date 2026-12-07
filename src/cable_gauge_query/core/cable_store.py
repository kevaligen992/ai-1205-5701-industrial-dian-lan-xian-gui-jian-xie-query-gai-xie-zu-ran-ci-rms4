"""SQLite WAL storage, atomic JSON snapshots, config hashing, and typed errors."""

from __future__ import annotations

import hashlib
import json
import os
import random
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


class CableGaugeError(Exception):
    """Base error with structured error code for HTTP and CLI diagnostics."""

    code: str = "CABLE_GAUGE_ERROR"
    http_status: int = 400

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_code": self.code,
            "message": self.message,
            "details": self.details,
        }


class LexerError(CableGaugeError):
    code = "LEXER_INVALID_INPUT"
    http_status = 422


class CycleDetectedError(CableGaugeError):
    code = "SYNGRAPH_CYCLE_DETECTED"
    http_status = 422


class EditionOverlapError(CableGaugeError):
    code = "EDITION_WINDOW_OVERLAP"
    http_status = 409


class StaleVersionError(CableGaugeError):
    code = "OPTIMISTIC_LOCK_CONFLICT"
    http_status = 409


class CacheStaleError(CableGaugeError):
    code = "CACHE_SIGNATURE_STALE"
    http_status = 412


class SafetyDowngradeError(CableGaugeError):
    code = "FLAME_DOWNGRADE_BLOCKED"
    http_status = 422


class CalibrationError(CableGaugeError):
    code = "CALIBRATION_INPUT_INVALID"
    http_status = 422


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 Z format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def locate_project_root() -> Path:
    """Locate repository root relative to this module (works under read-only mounts)."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "configs").is_dir() and (parent / "sample_data").is_dir():
            return parent
    return here.parents[3]


def resolve_state_dir(explicit_dir: Path | str | None = None) -> Path:
    """Return a writable runtime directory without writing to read-only project root."""
    if explicit_dir is not None:
        target = Path(explicit_dir)
    elif os.environ.get("CABLE_STATE_DIR"):
        target = Path(os.environ["CABLE_STATE_DIR"])
    else:
        target = Path(tempfile.gettempdir()) / "cable_gauge_query_state"
    target.mkdir(parents=True, exist_ok=True)
    return target


def load_defaults_config(config_path: Path | str | None = None) -> dict[str, Any]:
    """Load default JSON configuration from explicit path, env var, or package root."""
    if config_path is not None:
        path = Path(config_path)
    elif os.environ.get("CABLE_CONFIG_PATH"):
        path = Path(os.environ["CABLE_CONFIG_PATH"])
    else:
        path = locate_project_root() / "configs" / "cable_gauge_defaults.json"
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def compute_config_hash(payload: dict[str, Any]) -> str:
    """Produce a deterministic SHA-256 hex prefix for configuration/dictionary dicts."""
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def seeded_rng(seed: int | None = None) -> random.Random:
    """Return an isolated local Random instance so global random state stays untouched."""
    resolved = int(os.environ.get("CABLE_SEED", "20261205")) if seed is None else seed
    return random.Random(resolved)


def atomic_write_json(target: Path | str, payload: Any) -> Path:
    """Write JSON via temp file in target directory and atomic os.replace."""
    path = Path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return path


def atomic_read_json(target: Path | str, default: Any = None) -> Any:
    """Read JSON snapshot if present, returning default when absent."""
    path = Path(target)
    if not path.is_file():
        return default
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


class WalDatabase:
    """Thread-safe SQLite WAL connection helper with explicit IMMEDIATE transactions."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_wal()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_wal(self) -> None:
        conn = self._connect()
        try:
            mode_row = conn.execute("PRAGMA journal_mode").fetchone()
            if mode_row and str(mode_row[0]).lower() != "wal":
                conn.execute("PRAGMA journal_mode=WAL")
        finally:
            conn.close()

    def journal_mode(self) -> str:
        conn = self._connect()
        try:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            return str(row[0]).lower() if row else ""
        finally:
            conn.close()

    @contextmanager
    def begin_immediate(self) -> Iterator[sqlite3.Connection]:
        """Acquire SQLite WAL write lock upfront to prevent dirty read-modify-write races."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    @contextmanager
    def read_only(self) -> Iterator[sqlite3.Connection]:
        """Open a consistent WAL snapshot reader."""
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            yield conn
            conn.execute("COMMIT")
        finally:
            conn.close()
