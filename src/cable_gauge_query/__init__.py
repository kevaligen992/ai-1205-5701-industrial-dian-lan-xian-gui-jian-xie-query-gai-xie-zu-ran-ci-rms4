"""Industrial cable AWG/metric query rewriting and flame-grade governance package."""

from .core.cable_store import (
    CableGaugeError,
    CacheStaleError,
    CalibrationError,
    CycleDetectedError,
    EditionOverlapError,
    LexerError,
    SafetyDowngradeError,
    StaleVersionError,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "CableGaugeError",
    "CacheStaleError",
    "CalibrationError",
    "CycleDetectedError",
    "EditionOverlapError",
    "LexerError",
    "SafetyDowngradeError",
    "StaleVersionError",
]
