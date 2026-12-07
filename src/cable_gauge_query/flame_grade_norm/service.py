"""Public service facade for M2 (flame_grade_norm)."""

from __future__ import annotations

from typing import Sequence

from ..awg_gauge_lexer.contracts import LexedCableQuery
from .contracts import FlameGradeSpec
from .flame_mapper import count_illegal_transitions, normalize_flame_grade, viterbi_decode_bio


class FlameGradeNormService:
    """Normalize flame-retardant, fire-survival, LSZH, and armor specs via Viterbi BIO."""

    def normalize(
        self,
        lexed: LexedCableQuery,
        raw_emissions_override: Sequence[dict[str, float]] | None = None,
    ) -> FlameGradeSpec:
        return normalize_flame_grade(lexed, raw_emissions_override=raw_emissions_override)

    def validate_bio_sequence(self, tags: Sequence[str]) -> dict[str, int | bool]:
        violations = count_illegal_transitions(tags)
        return {"valid": violations == 0, "illegal_transitions": violations}

    def decode_bio(self, lexed: LexedCableQuery) -> dict[str, object]:
        seq, blocked = viterbi_decode_bio(lexed.tokens)
        return {
            "tokens": [{"surface": t.surface, "tag": t.tag} for t in seq],
            "illegal_transitions_blocked": blocked,
        }
