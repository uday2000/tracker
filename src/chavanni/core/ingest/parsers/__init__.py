"""Statement parsers package: one parser list and the shared interface."""

from chavanni.core.ingest.parsers import cas_pdf, cdsl_dpc9, chavanni_csv, hdfc, mapped, zerodha
from chavanni.core.ingest.parsers.interface import (
    PARSERS,
    Detection,
    Parser,
    detect,
    match_accounts,
    parse,
)

PARSERS.extend(
    [
        cas_pdf.PARSER,
        zerodha.PARSER,
        hdfc.PARSER,
        cdsl_dpc9.DPC9_PARSER,
        cdsl_dpc9.CSV_PARSER,
        chavanni_csv.PARSER,
        mapped.PARSER,
    ]
)

__all__ = [
    "PARSERS",
    "Detection",
    "Parser",
    "detect",
    "match_accounts",
    "parse",
]
