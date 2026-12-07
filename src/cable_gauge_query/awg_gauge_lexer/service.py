"""Public service facade for M1 (awg_gauge_lexer)."""

from __future__ import annotations

from typing import Any

from ..core.cable_store import load_defaults_config
from .contracts import LexedCableQuery
from .gauge_scanner import IEC_60228_SECTIONS, awg_to_mm2, scan_cable_query


class AwgGaugeLexerService:
    """Stateless lexer service transforming mixed AWG/mm2 strings into LexedCableQuery."""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        cfg = config or load_defaults_config()
        lexer_cfg = cfg.get("lexer", {})
        self.snap_tolerance = float(lexer_cfg.get("awg_snap_tolerance", 0.12))
        sections = lexer_cfg.get("iec60228_sections_mm2")
        self.sections: tuple[float, ...] = (
            tuple(float(x) for x in sections) if sections else IEC_60228_SECTIONS
        )

    def lex(self, raw_query: str) -> LexedCableQuery:
        """Lex and align an industrial procurement cable query."""
        return scan_cable_query(
            raw_query=raw_query,
            sections=self.sections,
            snap_tolerance=self.snap_tolerance,
        )

    def convert_awg(self, awg_token: str) -> dict[str, float | str]:
        """Convert single AWG designation to exact and IEC-60228 snapped mm2 area."""
        exact, snapped, delta_pct = awg_to_mm2(
            awg_token,
            sections=self.sections,
            snap_tolerance=self.snap_tolerance,
        )
        return {
            "awg": awg_token.strip().upper(),
            "exact_mm2": exact,
            "snapped_mm2": snapped,
            "snap_delta_pct": delta_pct,
        }
