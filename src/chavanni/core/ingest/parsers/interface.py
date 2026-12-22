"""One internal parser interface: detect with a reason and confidence, then parse."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass

from chavanni.core.ingest.accounts import match_accounts
from chavanni.core.ingest.models import IngestionError, ParsedStatement


@dataclass(frozen=True, slots=True)
class Detection:
    """Which parser claimed a file, why, and how sure it is."""

    parser: str
    reason: str
    confidence: float


DetectFn = Callable[[bytes, str, str | None], Detection | None]
ParseFn = Callable[[bytes, str | None, str | None, str | None], ParsedStatement]


@dataclass(frozen=True, slots=True)
class Parser:
    """A statement parser registered in the one parser list."""

    name: str
    detect: DetectFn
    parse: ParseFn


PARSERS: list[Parser] = []


def detect(raw_bytes: bytes, filename: str, source_kind: str | None = None) -> Detection:
    """Detect the parser for a file; keep the error messages of the old detect step."""
    kind = source_kind.strip().lower() if source_kind and source_kind.strip() else None
    best: Detection | None = None
    for parser in PARSERS:
        detection = parser.detect(raw_bytes, filename, kind)
        if detection is None:
            continue
        if best is None or detection.confidence > best.confidence:
            best = detection
    if best is None:
        if kind is not None:
            raise IngestionError(f"Unsupported source_kind '{source_kind}'.")
        raise IngestionError(
            f"Unrecognized file format for '{filename}'. Supported: CAS PDF, Zerodha CSV/XLSX, HDFC Securities AGTS CSV, "
            "CDSL DPC9/CSV, Chavanni CSV."
        )
    return best


def _accepts_context(fn: Callable[..., object]) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "context" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def parse(
    detection: Detection,
    raw_bytes: bytes,
    filename: str | None,
    *,
    password: str | None = None,
    source_kind: str | None = None,
    context: object | None = None,
) -> ParsedStatement:
    """Parse with the parser named by a detection; context is only passed to parsers that accept it."""
    for parser in PARSERS:
        if parser.name == detection.parser:
            if context is not None and _accepts_context(parser.parse):
                return parser.parse(raw_bytes, filename, password, source_kind, context=context)
            return parser.parse(raw_bytes, filename, password, source_kind)
    raise IngestionError(f"Unknown parser '{detection.parser}'.")


__all__ = [
    "PARSERS",
    "Detection",
    "Parser",
    "detect",
    "match_accounts",
    "parse",
]
