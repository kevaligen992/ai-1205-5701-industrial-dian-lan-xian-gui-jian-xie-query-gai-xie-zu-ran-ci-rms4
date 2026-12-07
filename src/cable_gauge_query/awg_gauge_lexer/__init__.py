"""M1: Industrial AWG/metric cross-section lexer with NFKC offset alignment."""

from .contracts import CharSpan, CoreSpec, GaugeToken, LexedCableQuery
from .service import AwgGaugeLexerService

__all__ = [
    "AwgGaugeLexerService",
    "CharSpan",
    "CoreSpec",
    "GaugeToken",
    "LexedCableQuery",
]
