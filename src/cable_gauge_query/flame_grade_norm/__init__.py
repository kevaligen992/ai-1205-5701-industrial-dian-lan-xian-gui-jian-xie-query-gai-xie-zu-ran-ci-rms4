"""M2: Cable flame-retardant / fire-survival standard normalizer and BIO decoder."""

from .contracts import FLAME_TIER_NAMES, BioTaggedToken, FlameGradeSpec
from .service import FlameGradeNormService

__all__ = [
    "BioTaggedToken",
    "FLAME_TIER_NAMES",
    "FlameGradeNormService",
    "FlameGradeSpec",
]
