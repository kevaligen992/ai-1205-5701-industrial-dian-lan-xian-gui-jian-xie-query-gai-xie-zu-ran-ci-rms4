"""Viterbi-constrained BIO sequence tagger and GB/IEC/UL flame-grade lattice mapper."""

from __future__ import annotations

import re
from typing import Sequence

from ..awg_gauge_lexer.contracts import GaugeToken, LexedCableQuery
from .contracts import FLAME_TIER_NAMES, BioTaggedToken, FlameGradeSpec

BIO_TAGS: tuple[str, ...] = (
    "O",
    "B-FLAME",
    "I-FLAME",
    "B-INSUL",
    "I-INSUL",
    "B-ARMOR",
    "I-ARMOR",
    "B-GAUGE",
    "I-GAUGE",
)

_NEG_INF = -1e9

_FLAME_MODIFIERS: dict[str, tuple[int, int, bool]] = {
    # token -> (flame_tier, fire_survival_min, halogen_free)
    "WDZAN": (4, 90, True),
    "WDZBN": (3, 90, True),
    "WDZCN": (2, 90, True),
    "WDZA": (4, 0, True),
    "WDZB": (3, 0, True),
    "WDZC": (2, 0, True),
    "WDZD": (1, 0, True),
    "WDZN": (2, 90, True),
    "WDZ": (2, 0, True),
    "ZAN": (4, 90, False),
    "ZBN": (3, 90, False),
    "ZCN": (2, 90, False),
    "ZA": (4, 0, False),
    "ZB": (3, 0, False),
    "ZC": (2, 0, False),
    "ZD": (1, 0, False),
    "ZR": (2, 0, False),
    "NH": (2, 90, False),
    "LSZH": (2, 0, True),
    "LSOH": (2, 0, True),
    "CMP": (4, 0, True),
    "CMR": (3, 0, False),
    "FT4": (3, 0, False),
    "FT1": (2, 0, False),
    "VW-1": (2, 0, False),
    "低烟无卤": (2, 0, True),
    "无卤低烟": (2, 0, True),
    "阻燃A级": (4, 0, False),
    "A级阻燃": (4, 0, False),
    "阻燃B级": (3, 0, False),
    "B级阻燃": (3, 0, False),
    "阻燃C级": (2, 0, False),
    "C级阻燃": (2, 0, False),
    "阻燃": (2, 0, False),
    "耐火": (2, 90, False),
    "消防": (3, 90, True),
}

_INSULATION_FAMILIES: dict[str, tuple[str, int, bool]] = {
    # family -> (base_family, min_fire_min, inherent_lszh)
    "YJV": ("YJV", 0, False),
    "YJY": ("YJY", 0, True),
    "YJLV": ("YJLV", 0, False),
    "YJLY": ("YJLY", 0, True),
    "VV": ("VV", 0, False),
    "VLV": ("VLV", 0, False),
    "KVV": ("KVV", 0, False),
    "KYJY": ("KYJY", 0, True),
    "BYJ": ("BYJ", 0, True),
    "BV": ("BV", 0, False),
    "BVR": ("BVR", 0, False),
    "RVV": ("RVV", 0, False),
    "RYJS": ("RYJS", 0, True),
    "BTTZ": ("BTTZ", 180, True),
    "BTLY": ("BTLY", 180, True),
    "NG-A": ("NG-A", 180, True),
}

_ARMOR_CODES: dict[str, str] = {
    "22": "22",
    "23": "23",
    "32": "32",
    "33": "33",
    "42": "42",
    "43": "43",
    "STA": "22",
    "SWA": "32",
    "铠装": "22",
    "钢带": "22",
    "钢丝": "32",
}

_PREFIX_TAIL_RE = re.compile(
    r"^(?:(?P<flame>WDZ[A-D]?N?|Z[A-D]N?|ZR|NH)-?)?"
    r"(?P<fam>YJV|YJY|YJLV|YJLY|VV|VLV|KVV|KYJY|BYJ|BVR|BV|RVV|RYJS|BTTZ|BTLY|NG-A)"
    r"(?P<armor>22|23|32|33|42|43)?$",
    re.IGNORECASE,
)


def is_legal_bio_transition(prev_tag: str, next_tag: str) -> bool:
    """Enforce strict BIO boundary transitions."""
    if next_tag == "O" or next_tag.startswith("B-"):
        return True
    if not next_tag.startswith("I-"):
        return False
    entity = next_tag[2:]
    return prev_tag in {f"B-{entity}", f"I-{entity}"}


def count_illegal_transitions(tags: Sequence[str]) -> int:
    """Count BIO grammar violations in a raw tag sequence."""
    if not tags:
        return 0
    bad = 1 if tags[0].startswith("I-") else 0
    for idx in range(1, len(tags)):
        if not is_legal_bio_transition(tags[idx - 1], tags[idx]):
            bad += 1
    return bad


def _token_emissions(token: GaugeToken, prev_norm: str | None) -> dict[str, float]:
    """Compute per-tag emission scores for a lexed token."""
    scores: dict[str, float] = {tag: -1.5 for tag in BIO_TAGS}
    scores["O"] = 0.4
    norm = token.normalized.upper() if token.normalized.isascii() else token.normalized

    if token.kind in {"CORE_BUNDLE", "AWG_GAUGE", "METRIC_GAUGE"}:
        scores["B-GAUGE"] = 4.5
        scores["I-GAUGE"] = 2.0
        scores["O"] = -2.0
        return scores

    m = _PREFIX_TAIL_RE.match(norm)
    if m:
        if m.group("flame") and not m.group("fam"):
            scores["B-FLAME"] = 3.8
        elif m.group("fam"):
            scores["B-INSUL"] = 4.2
            scores["I-INSUL"] = 1.6
            if m.group("flame"):
                scores["B-FLAME"] = 2.2
            return scores

    if norm in _FLAME_MODIFIERS or any(k in norm for k in ("阻燃", "耐火", "无卤")):
        if prev_norm == norm:
            # Penalize duplicate adjacent modifier spam so Viterbi collapses or treats repeat as O
            scores["O"] = 1.8
            scores["I-FLAME"] = 0.8
            scores["B-FLAME"] = 0.3
        else:
            scores["B-FLAME"] = 4.0
            scores["I-FLAME"] = 2.6
        return scores

    if norm in _INSULATION_FAMILIES:
        scores["B-INSUL"] = 4.4
        scores["I-INSUL"] = 1.9
        return scores

    if norm in _ARMOR_CODES or norm.endswith("铠装"):
        scores["B-ARMOR"] = 3.9
        scores["I-ARMOR"] = 2.4
        return scores

    if prev_norm and prev_norm in _FLAME_MODIFIERS and norm in {"A级", "B级", "C级", "D级"}:
        scores["I-FLAME"] = 3.6
        scores["B-FLAME"] = 1.2
    return scores


def viterbi_decode_bio(
    tokens: Sequence[GaugeToken],
    raw_emissions_override: Sequence[dict[str, float]] | None = None,
) -> tuple[list[BioTaggedToken], int]:
    """Decode legal BIO tag path via Viterbi while reporting greedy violations blocked."""
    if not tokens:
        return [], 0

    emission_table: list[dict[str, float]] = []
    greedy_tags: list[str] = []
    prev_norm: str | None = None
    for idx, tok in enumerate(tokens):
        em = dict(raw_emissions_override[idx]) if raw_emissions_override else _token_emissions(tok, prev_norm)
        for tag in BIO_TAGS:
            em.setdefault(tag, -3.0)
        emission_table.append(em)
        greedy_tags.append(max(BIO_TAGS, key=lambda t: em[t]))
        prev_norm = tok.normalized.upper() if tok.normalized.isascii() else tok.normalized

    greedy_violations = count_illegal_transitions(greedy_tags)

    dp: list[dict[str, float]] = []
    backptr: list[dict[str, str]] = []

    first_dp: dict[str, float] = {}
    for tag in BIO_TAGS:
        if tag.startswith("I-"):
            first_dp[tag] = _NEG_INF
        else:
            first_dp[tag] = emission_table[0][tag]
    dp.append(first_dp)
    backptr.append({tag: "" for tag in BIO_TAGS})

    for t in range(1, len(tokens)):
        cur_dp: dict[str, float] = {}
        cur_bp: dict[str, str] = {}
        for nxt in BIO_TAGS:
            best_score = _NEG_INF
            best_prev = "O"
            for prev in BIO_TAGS:
                trans = 0.0 if is_legal_bio_transition(prev, nxt) else _NEG_INF
                if prev == nxt and nxt.startswith("I-"):
                    trans += 0.25
                cand = dp[t - 1][prev] + trans + emission_table[t][nxt]
                if cand > best_score:
                    best_score = cand
                    best_prev = prev
            cur_dp[nxt] = best_score
            cur_bp[nxt] = best_prev
        dp.append(cur_dp)
        backptr.append(cur_bp)

    last_tag = max(BIO_TAGS, key=lambda tag: dp[-1][tag])
    decoded_tags = [last_tag]
    for t in range(len(tokens) - 1, 0, -1):
        last_tag = backptr[t][last_tag]
        decoded_tags.append(last_tag)
    decoded_tags.reverse()

    result = [
        BioTaggedToken(
            surface=tok.surface,
            normalized=tok.normalized,
            tag=tag,
            emission_score=emission_table[idx][tag],
        )
        for idx, (tok, tag) in enumerate(zip(tokens, decoded_tags))
    ]
    return result, greedy_violations


def _apply_flame_tuple(
    current: tuple[int, int, bool],
    update: tuple[int, int, bool],
) -> tuple[int, int, bool]:
    return (
        max(current[0], update[0]),
        max(current[1], update[1]),
        current[2] or update[2],
    )


def normalize_flame_grade(
    lexed: LexedCableQuery,
    raw_emissions_override: Sequence[dict[str, float]] | None = None,
) -> FlameGradeSpec:
    """Normalize flame-retardant, fire-survival, LSZH, and armor attributes from lexed query."""
    bio_tokens, blocked_count = viterbi_decode_bio(lexed.tokens, raw_emissions_override)
    flame_state = (0, 0, False)
    insulation_code = "YJV"
    found_insul = False
    armored = False
    armor_code: str | None = None
    diagnostics: list[str] = []

    for btok in bio_tokens:
        norm = btok.normalized.upper() if btok.normalized.isascii() else btok.normalized
        m = _PREFIX_TAIL_RE.match(norm)
        if m:
            if m.group("flame"):
                flame_state = _apply_flame_tuple(
                    flame_state,
                    _FLAME_MODIFIERS.get(m.group("flame").upper(), (2, 0, False)),
                )
            fam_raw = m.group("fam").upper()
            if fam_raw in _INSULATION_FAMILIES:
                insulation_code, min_fire, inh_lszh = _INSULATION_FAMILIES[fam_raw]
                found_insul = True
                flame_state = _apply_flame_tuple(flame_state, (0, min_fire, inh_lszh))
                if fam_raw in {"BTTZ", "BTLY", "NG-A"}:
                    flame_state = _apply_flame_tuple(flame_state, (4, 180, True))
                    armored = True
            if m.group("armor"):
                armored = True
                armor_code = m.group("armor")
            continue

        if norm in _FLAME_MODIFIERS:
            flame_state = _apply_flame_tuple(flame_state, _FLAME_MODIFIERS[norm])
        else:
            for key, val in _FLAME_MODIFIERS.items():
                if not key.isascii() and key in norm:
                    flame_state = _apply_flame_tuple(flame_state, val)

        if norm in _INSULATION_FAMILIES:
            insulation_code, min_fire, inh_lszh = _INSULATION_FAMILIES[norm]
            found_insul = True
            flame_state = _apply_flame_tuple(flame_state, (0, min_fire, inh_lszh))
            if norm in {"BTTZ", "BTLY", "NG-A"}:
                flame_state = _apply_flame_tuple(flame_state, (4, 180, True))
                armored = True

        if norm in _ARMOR_CODES:
            armored = True
            armor_code = armor_code or _ARMOR_CODES[norm]

    if lexed.conductor_material == "Al" and insulation_code == "YJV":
        insulation_code = "YJLV"
    if not found_insul:
        diagnostics.append("DEFAULT_INSULATION_YJV")

    tier, fire_min, lszh = flame_state
    if lszh and insulation_code == "YJV":
        insulation_code = "YJY"
        if armor_code == "22":
            armor_code = "23"
    tier_label = FLAME_TIER_NAMES.get(tier, "ZC")
    if insulation_code in {"BTTZ", "BTLY", "NG-A"}:
        prefix = "WDZAN"
    elif tier == 0 and fire_min == 0 and not lszh:
        prefix = "NONE"
    else:
        lszh_part = "WD" if lszh else ""
        tier_part = tier_label if tier > 0 else ("ZC" if lszh or fire_min > 0 else "")
        fire_part = "N" if fire_min >= 90 else ""
        if not lszh and fire_min >= 90 and tier <= 2:
            prefix = "NH"
        else:
            prefix = f"{lszh_part}{tier_part}{fire_part}".strip() or "ZC"

    family = f"{insulation_code}{armor_code or ''}" if insulation_code not in {"BTTZ", "BTLY", "NG-A"} else insulation_code
    canonical_model = family if prefix == "NONE" else f"{prefix}-{family}"

    return FlameGradeSpec(
        canonical_prefix=prefix,
        canonical_family=family,
        canonical_model=canonical_model,
        flame_tier=tier,
        flame_tier_label=tier_label,
        fire_survival_min=fire_min,
        halogen_free=lszh,
        armored=armored,
        armor_code=armor_code,
        insulation_code=insulation_code,
        bio_sequence=tuple(bio_tokens),
        illegal_transitions_blocked=blocked_count,
        diagnostics=tuple(diagnostics),
    )
