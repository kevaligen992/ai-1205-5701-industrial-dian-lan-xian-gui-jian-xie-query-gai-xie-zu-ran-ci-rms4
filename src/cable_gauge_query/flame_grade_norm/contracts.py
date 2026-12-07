"""Explicit data contracts for M2 (flame_grade_norm)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


FLAME_TIER_NAMES: dict[int, str] = {
    0: "NONE",
    1: "ZD",
    2: "ZC",
    3: "ZB",
    4: "ZA",
}


@dataclass(frozen=True)
class BioTaggedToken:
    """Single token annotated by Viterbi BIO decoder."""

    surface: str
    normalized: str
    tag: str
    emission_score: float


@dataclass(frozen=True)
class FlameGradeSpec:
    """Normalized flame-retardant, fire-survival, LSZH, and armor lattice specification."""

    canonical_prefix: str
    canonical_family: str
    canonical_model: str
    flame_tier: int
    flame_tier_label: str
    fire_survival_min: int
    halogen_free: bool
    armored: bool
    armor_code: str | None
    insulation_code: str
    bio_sequence: tuple[BioTaggedToken, ...]
    illegal_transitions_blocked: int
    diagnostics: tuple[str, ...] = ()

    def safety_vector(self) -> tuple[float, float, float, float]:
        """Numeric safety feature vector [flame_tier/4, fire_min/180, lszh, armored]."""
        return (
            round(self.flame_tier / 4.0, 4),
            round(min(self.fire_survival_min, 180) / 180.0, 4),
            1.0 if self.halogen_free else 0.0,
            1.0 if self.armored else 0.0,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "canonical_prefix": self.canonical_prefix,
            "canonical_family": self.canonical_family,
            "canonical_model": self.canonical_model,
            "flame_tier": self.flame_tier,
            "flame_tier_label": self.flame_tier_label,
            "fire_survival_min": self.fire_survival_min,
            "halogen_free": self.halogen_free,
            "armored": self.armored,
            "armor_code": self.armor_code,
            "insulation_code": self.insulation_code,
            "safety_vector": list(self.safety_vector()),
            "bio_sequence": [
                {
                    "surface": t.surface,
                    "normalized": t.normalized,
                    "tag": t.tag,
                    "emission_score": round(t.emission_score, 4),
                }
                for t in self.bio_sequence
            ],
            "illegal_transitions_blocked": self.illegal_transitions_blocked,
            "diagnostics": list(self.diagnostics),
        }
