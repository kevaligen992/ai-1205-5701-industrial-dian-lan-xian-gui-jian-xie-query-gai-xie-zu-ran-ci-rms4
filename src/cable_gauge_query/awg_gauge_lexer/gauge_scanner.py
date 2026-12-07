"""NFKC-aligned scanner and AWG-to-IEC60228 cross-section lexer."""

from __future__ import annotations

import math
import re
import unicodedata
from typing import Iterable

from ..core.cable_store import LexerError
from .contracts import CharSpan, CoreSpec, GaugeToken, LexedCableQuery

IEC_60228_SECTIONS: tuple[float, ...] = (
    0.5, 0.75, 1.0, 1.5, 2.5, 4.0, 6.0, 10.0, 16.0, 25.0,
    35.0, 50.0, 70.0, 95.0, 120.0, 150.0, 185.0, 240.0, 300.0, 400.0,
)

# Combined pattern ordered from most specific multi-part specs to individual qualifiers
_BUNDLE_RE = re.compile(
    r"(?P<c1>\d+)\s*[xX*×]\s*(?P<g1>(?:AWG\s*#?\s*(?:[1-4]/0|0{1,4}|\d{1,2}))|"
    r"(?:(?:[1-4]/0|\d+(?:\.\d+)?)\s*AWG)|(?:\d+(?:\.\d+)?))\s*"
    r"(?:mm2|mm\^2|平方|sqmm)?"
    r"(?:\s*\+\s*(?P<c2>\d+)\s*[xX*×]\s*(?P<g2>(?:AWG\s*#?\s*(?:[1-4]/0|0{1,4}|\d{1,2}))|"
    r"(?:(?:[1-4]/0|\d+(?:\.\d+)?)\s*AWG)|(?:\d+(?:\.\d+)?))\s*(?:mm2|mm\^2|平方|sqmm)?)?",
    re.IGNORECASE,
)
_SPLIT_CORE_RE = re.compile(
    r"(?P<phase>\d+)\s*\+\s*(?P<neutral>\d+)\s*[芯cC]\s*(?P<area>\d+(?:\.\d+)?)\s*(?:mm2|平方)?",
    re.IGNORECASE,
)
_STANDALONE_AWG_RE = re.compile(
    r"(?:AWG\s*#?\s*(?P<a1>[1-4]/0|0{1,4}|\d{1,2}))|(?:(?P<a2>[1-4]/0|0{1,4}|\d{1,2})\s*AWG)",
    re.IGNORECASE,
)
_STANDALONE_MM2_RE = re.compile(
    r"(?P<area>\d+(?:\.\d+)?)\s*(?:mm2|mm\^2|平方毫米|平方|sqmm)",
    re.IGNORECASE,
)
_VOLTAGE_RE = re.compile(r"(?P<v>\d+(?:\.\d+)?/\d+(?:\.\d+)?)\s*(?P<unit>kv|v)", re.IGNORECASE)
_ALPHANUM_RE = re.compile(
    r"[A-Da-d]级阻燃|阻燃[A-Da-d]级|[A-Za-z][A-Za-z0-9\-]*|[\u4e00-\u9fa5]+"
)

_CONDUCTOR_AL_HINTS = ("YJLV", "YJLY", "VLV", "JKLYJ", "铝")
_CONDUCTOR_TINNED_HINTS = ("镀锡", "TINNED")


def build_nfkc_alignment(raw_text: str) -> tuple[str, list[tuple[int, int]]]:
    """Normalize text with NFKC while maintaining exact [start, end) raw character offsets.

     guard: full-width characters, superscripts (mm² -> mm2), and combining accents
    change string length under NFKC; mapping each normalized codepoint back to its raw
    grapheme cluster prevents off-by-N entity span slicing bugs.
    """
    if not isinstance(raw_text, str):
        raise LexerError("raw_query must be a string")
    clusters: list[tuple[int, int]] = []
    idx = 0
    n = len(raw_text)
    while idx < n:
        end = idx + 1
        while end < n and unicodedata.combining(raw_text[end]) != 0:
            end += 1
        clusters.append((idx, end))
        idx = end

    norm_chars: list[str] = []
    char_spans: list[tuple[int, int]] = []
    for c_start, c_end in clusters:
        cluster = raw_text[c_start:c_end]
        folded = unicodedata.normalize("NFKC", cluster)
        for ch in folded:
            if unicodedata.category(ch) == "Mn":
                continue
            if ch == "×":
                ch = "x"
            elif ch == "−":
                ch = "-"
            norm_chars.append(ch)
            char_spans.append((c_start, c_end))
    return "".join(norm_chars), char_spans


def parse_awg_index(awg_token: str) -> int:
    """Convert AWG designation ('4/0', '000', '12') into ASTM B258 gauge integer n."""
    cleaned = re.sub(r"(?i)awg|#|\s+", "", awg_token)
    if "/" in cleaned:
        zeros = int(cleaned.split("/", 1)[0])
        if zeros < 1 or zeros > 4:
            raise LexerError(f"Unsupported AWG /0 designation: {awg_token}")
        return 1 - zeros
    if cleaned in {"0", "00", "000", "0000"}:
        return 1 - len(cleaned)
    val = int(cleaned)
    if val < 1 or val > 40:
        raise LexerError(f"AWG gauge out of range [4/0..40]: {awg_token}")
    return val


def awg_to_mm2(
    awg_token: str,
    sections: Iterable[float] = IEC_60228_SECTIONS,
    snap_tolerance: float = 0.12,
) -> tuple[float, float, float]:
    """Compute exact ASTM B258 mm2 area and snap to IEC 60228 standard section."""
    n = parse_awg_index(awg_token)
    exact_mm2 = 0.012668 * math.pow(92.0, (36.0 - n) / 19.5)
    section_list = tuple(sections)
    nearest = min(section_list, key=lambda sec: abs(sec - exact_mm2) / max(exact_mm2, 1e-9))
    rel_delta = abs(nearest - exact_mm2) / max(exact_mm2, 1e-9)
    snapped = nearest if rel_delta <= snap_tolerance else round(exact_mm2, 3)
    return round(exact_mm2, 4), float(snapped), round(rel_delta * 100.0, 2)


def _span_from_norm_range(
    norm_start: int,
    norm_end: int,
    char_spans: list[tuple[int, int]],
) -> CharSpan:
    if norm_start >= norm_end or norm_start < 0 or norm_end > len(char_spans):
        return CharSpan(0, 0)
    raw_start = char_spans[norm_start][0]
    raw_end = char_spans[norm_end - 1][1]
    return CharSpan(raw_start, raw_end)


def _parse_single_gauge(
    gauge_text: str,
    sections: tuple[float, ...],
    snap_tolerance: float,
) -> tuple[float, str, str | None, float | None, float]:
    awg_m = _STANDALONE_AWG_RE.fullmatch(gauge_text.strip())
    if awg_m:
        raw_awg = awg_m.group("a1") or awg_m.group("a2") or gauge_text.strip()
        exact, snapped, delta_pct = awg_to_mm2(raw_awg, sections, snap_tolerance)
        return snapped, "AWG", raw_awg.upper(), exact, delta_pct
    val = float(gauge_text.strip())
    if val <= 0.0 or val > 2000.0:
        raise LexerError(f"Invalid metric section area: {gauge_text}")
    return val, "MM2", None, None, 0.0


def scan_cable_query(
    raw_query: str,
    sections: tuple[float, ...] = IEC_60228_SECTIONS,
    snap_tolerance: float = 0.12,
) -> LexedCableQuery:
    """Lex mixed AWG/metric/Chinese industrial cable query preserving raw character offsets."""
    if not raw_query or not raw_query.strip():
        raise LexerError("Empty procurement query")

    norm_query, char_spans = build_nfkc_alignment(raw_query)
    occupied: list[tuple[int, int]] = []
    tokens: list[GaugeToken] = []
    cores: list[CoreSpec] = []
    diagnostics: list[str] = []

    def _is_free(start: int, end: int) -> bool:
        return all(end <= os_ or start >= oe_ for os_, oe_ in occupied)

    def _claim(start: int, end: int) -> None:
        occupied.append((start, end))

    for match in _BUNDLE_RE.finditer(norm_query):
        s, e = match.span()
        if not _is_free(s, e):
            continue
        c1 = int(match.group("c1"))
        g1 = match.group("g1")
        if c1 <= 0 or c1 > 128:
            continue
        area1, unit1, raw_awg1, exact1, delta1 = _parse_single_gauge(g1, sections, snap_tolerance)
        cores.append(
            CoreSpec(
                count=c1,
                area_mm2=area1,
                source_unit=unit1,
                raw_awg=raw_awg1,
                exact_awg_mm2=exact1,
                snap_delta_pct=delta1,
                role="phase",
            )
        )
        norm_parts = [f"{c1}x{area1:g}"]
        if match.group("c2") and match.group("g2"):
            c2 = int(match.group("c2"))
            g2 = match.group("g2")
            area2, unit2, raw_awg2, exact2, delta2 = _parse_single_gauge(g2, sections, snap_tolerance)
            cores.append(
                CoreSpec(
                    count=c2,
                    area_mm2=area2,
                    source_unit=unit2,
                    raw_awg=raw_awg2,
                    exact_awg_mm2=exact2,
                    snap_delta_pct=delta2,
                    role="pe_neutral",
                )
            )
            norm_parts.append(f"{c2}x{area2:g}")
        _claim(s, e)
        span = _span_from_norm_range(s, e, char_spans)
        tokens.append(
            GaugeToken(
                kind="CORE_BUNDLE",
                normalized="+".join(norm_parts),
                surface=span.slice_from(raw_query),
                span=span,
                metadata={"unit": unit1},
            )
        )

    for match in _SPLIT_CORE_RE.finditer(norm_query):
        s, e = match.span()
        if not _is_free(s, e):
            continue
        phase_cnt = int(match.group("phase"))
        neutral_cnt = int(match.group("neutral"))
        area = float(match.group("area"))
        neutral_area = min(sections, key=lambda sec: abs(sec - area * 0.5))
        cores.append(CoreSpec(count=phase_cnt, area_mm2=area, source_unit="MM2", role="phase"))
        cores.append(CoreSpec(count=neutral_cnt, area_mm2=neutral_area, source_unit="MM2", role="pe_neutral"))
        _claim(s, e)
        span = _span_from_norm_range(s, e, char_spans)
        tokens.append(
            GaugeToken(
                kind="CORE_BUNDLE",
                normalized=f"{phase_cnt}x{area:g}+{neutral_cnt}x{neutral_area:g}",
                surface=span.slice_from(raw_query),
                span=span,
                metadata={"inferred_neutral_mm2": neutral_area},
            )
        )

    for match in _STANDALONE_AWG_RE.finditer(norm_query):
        s, e = match.span()
        if not _is_free(s, e):
            continue
        raw_awg = match.group("a1") or match.group("a2") or match.group(0)
        exact, snapped, delta_pct = awg_to_mm2(raw_awg, sections, snap_tolerance)
        cores.append(
            CoreSpec(
                count=1,
                area_mm2=snapped,
                source_unit="AWG",
                raw_awg=raw_awg.upper(),
                exact_awg_mm2=exact,
                snap_delta_pct=delta_pct,
                role="phase",
            )
        )
        _claim(s, e)
        span = _span_from_norm_range(s, e, char_spans)
        tokens.append(
            GaugeToken(
                kind="AWG_GAUGE",
                normalized=f"1x{snapped:g}",
                surface=span.slice_from(raw_query),
                span=span,
                metadata={"raw_awg": raw_awg.upper(), "exact_mm2": exact},
            )
        )

    for match in _STANDALONE_MM2_RE.finditer(norm_query):
        s, e = match.span()
        if not _is_free(s, e):
            continue
        area = float(match.group("area"))
        cores.append(CoreSpec(count=1, area_mm2=area, source_unit="MM2", role="phase"))
        _claim(s, e)
        span = _span_from_norm_range(s, e, char_spans)
        tokens.append(
            GaugeToken(
                kind="METRIC_GAUGE",
                normalized=f"1x{area:g}",
                surface=span.slice_from(raw_query),
                span=span,
            )
        )

    voltage_kv: str | None = None
    for match in _VOLTAGE_RE.finditer(norm_query):
        s, e = match.span()
        if not _is_free(s, e):
            continue
        _claim(s, e)
        unit = match.group("unit").lower()
        voltage_kv = f"{match.group('v')}kV" if unit == "kv" else f"{match.group('v')}V"
        span = _span_from_norm_range(s, e, char_spans)
        tokens.append(
            GaugeToken(
                kind="VOLTAGE",
                normalized=voltage_kv,
                surface=span.slice_from(raw_query),
                span=span,
            )
        )

    conductor = "Cu"
    for match in _ALPHANUM_RE.finditer(norm_query):
        s, e = match.span()
        if not _is_free(s, e):
            continue
        word = match.group(0)
        upper = word.upper()
        if any(h in upper for h in _CONDUCTOR_AL_HINTS) or upper in {"AL", "ALUMINUM"}:
            conductor = "Al"
        elif any(h in upper for h in _CONDUCTOR_TINNED_HINTS):
            conductor = "TinnedCu"
        span = _span_from_norm_range(s, e, char_spans)
        tokens.append(
            GaugeToken(
                kind="SPEC_WORD",
                normalized=upper if word.isascii() else word,
                surface=span.slice_from(raw_query),
                span=span,
            )
        )

    tokens.sort(key=lambda t: t.span.start)
    total_area = round(sum(c.count * c.area_mm2 for c in cores), 4)
    if not cores:
        diagnostics.append("NO_GAUGE_DETECTED")
    return LexedCableQuery(
        raw_query=raw_query,
        normalized_query=norm_query.strip(),
        tokens=tuple(tokens),
        cores=tuple(cores),
        total_copper_area_mm2=total_area,
        voltage_kv=voltage_kv,
        conductor_material=conductor,
        diagnostics=tuple(diagnostics),
    )
