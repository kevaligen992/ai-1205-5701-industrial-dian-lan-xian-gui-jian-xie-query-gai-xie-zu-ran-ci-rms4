"""Explicit data contracts for M1 (awg_gauge_lexer)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class CharSpan:
    """Half-open [start, end) character span in the original raw query string."""

    start: int
    end: int

    def slice_from(self, raw_text: str) -> str:
        return raw_text[self.start : self.end]


@dataclass(frozen=True)
class CoreSpec:
    """Normalized conductor core group: count x metric cross-section (mm2)."""

    count: int
    area_mm2: float
    source_unit: str
    raw_awg: str | None = None
    exact_awg_mm2: float | None = None
    snap_delta_pct: float = 0.0
    role: str = "phase"


@dataclass(frozen=True)
class GaugeToken:
    """Lexed token with exact character-level span back to raw input."""

    kind: str
    normalized: str
    surface: str
    span: CharSpan
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LexedCableQuery:
    """Canonical output of awg_gauge_lexer for downstream modules."""

    raw_query: str
    normalized_query: str
    tokens: tuple[GaugeToken, ...]
    cores: tuple[CoreSpec, ...]
    total_copper_area_mm2: float
    voltage_kv: str | None
    conductor_material: str
    diagnostics: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_query": self.raw_query,
            "normalized_query": self.normalized_query,
            "tokens": [
                {
                    "kind": tok.kind,
                    "normalized": tok.normalized,
                    "surface": tok.surface,
                    "span": [tok.span.start, tok.span.end],
                    "metadata": tok.metadata,
                }
                for tok in self.tokens
            ],
            "cores": [
                {
                    "count": c.count,
                    "area_mm2": c.area_mm2,
                    "source_unit": c.source_unit,
                    "raw_awg": c.raw_awg,
                    "exact_awg_mm2": c.exact_awg_mm2,
                    "snap_delta_pct": c.snap_delta_pct,
                    "role": c.role,
                }
                for c in self.cores
            ],
            "total_copper_area_mm2": self.total_copper_area_mm2,
            "voltage_kv": self.voltage_kv,
            "conductor_material": self.conductor_material,
            "diagnostics": list(self.diagnostics),
        }
