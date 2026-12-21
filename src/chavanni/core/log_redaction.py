"""Mask PAN-shaped text and PRANs in log records (issues #30 and #31).

The web API no longer puts PANs in URLs, but an old bookmark, a hand-typed URL or an error message
can still carry one. `PanRedactingFilter` rewrites anything shaped like a PAN before a handler
writes the record. It also masks PRANs when their context or database registration identifies them.
"""

from __future__ import annotations

import codecs
import copy
import logging
import re
import string
import unicodedata
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

# A PAN in any case. The compact form is matched anywhere, also glued to other letters or digits
# (`idABCDE1234F2026`, a PAN+DOB CAS password) and next to a percent escape (`%3AABCDE1234F%3A`).
# The spaced, dashed or plus-joined form (`ABCDE 1234 F`, `ABCDE-1234-F`, `ABCDE+1234+F` as a
# form-encoded query writes a space) only as a separate word, so ordinary
# text such as "upserted 1234 rows" is left alone.
_PAN_SHAPED = re.compile(
    r"[A-Za-z]{5}[0-9]{4}[A-Za-z]"
    r"|(?<![A-Za-z0-9])[A-Za-z]{5}([ +-])[0-9]{4}\1[A-Za-z](?![A-Za-z0-9])"
)


# PRANs are 12 alphanumeric characters. A number shape alone is never enough: 12-digit fund
# folios and timestamps look the same. Mask a token only after the word PRAN, or when it is one
# of the PRANs the app knows from the database (`register_known_pran`).
_CONTEXT_PRAN = re.compile(
    r"(?i)\bpran\b(?:\s+(?:is|number|no\.?|id))?[\s:=#\-]*"
    r"((?:[A-Za-z0-9][ .\-]?){11}[A-Za-z0-9])(?![A-Za-z0-9])"
)
_PRAN_CHARS = frozenset(string.ascii_letters + string.digits + " .-")
_KNOWN_PRANS: set[str] = set()


def register_known_pran(value: object) -> None:
    """Remember a PRAN from the database so logs mask it even without the word PRAN."""
    text = "".join(str(value or "").split()).upper()
    if len(text) == 12 and text.isascii() and text.isalnum():
        _KNOWN_PRANS.add(text)


def register_known_prans(values: object) -> None:
    for value in values or ():  # type: ignore[union-attr]
        register_known_pran(value)


def _compact_pran(text: str) -> str:
    return re.sub(r"[ .-]", "", text).upper()


def _mask_pran_match(match: re.Match[str]) -> str:
    return "******" + _compact_pran(match.group(0))[-4:]


def _mask_context_pran_match(match: re.Match[str]) -> str:
    token = match.group(1)
    prefix = match.group(0)[: match.start(1) - match.start(0)]
    return prefix + "******" + _compact_pran(token)[-4:]


def _known_pran_pattern() -> re.Pattern[str] | None:
    if not _KNOWN_PRANS:
        return None
    pieces = []
    for pran in sorted(_KNOWN_PRANS):
        pieces.append(r"[ .\-]?".join(re.escape(ch) for ch in pran))
    return re.compile(
        r"(?i)(?<![A-Za-z0-9])(?:" + "|".join(pieces) + r")(?![A-Za-z0-9])"
    )


def _mask(match: re.Match[str]) -> str:
    compact = re.sub(r"[ +-]", "", match.group(0))
    return "******" + compact[-4:].upper()


_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_PAN_CHARS = frozenset(string.ascii_letters + string.digits + " +-%")


def _decode_percent_once_with_spans(
    text: str,
    spans: list[tuple[int, int]],
    decoded: list[bool],
    *,
    guard_literal_percent: bool,
) -> tuple[str, list[tuple[int, int]], list[bool]]:
    """Decode one round of `%XX` escapes, keeping each decoded character's span in the raw text.

    A contiguous run of escapes is decoded as UTF-8. A strict decoder tells us the exact byte
    span of every valid character (including a literal 3-byte U+FFFD) and of every ill-formed
    maximal subpart, so the raw spans stay aligned even for truncated or invalid UTF-8.

    When `guard_literal_percent` is true, a `%` that was already literal in the raw text may not
    consume hex digits produced by an earlier decoding round. Without that, a trailing `%3` before
    a percent-encoded token (for example `%3%63...` -> `%3c...` -> `<...`) can eat the token's
    first character on a later round and hide the token from every single decoding path.
    """
    out_chars: list[str] = []
    out_spans: list[tuple[int, int]] = []
    out_decoded: list[bool] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "%" and i + 2 < n and text[i + 1] in _HEX_DIGITS and text[i + 2] in _HEX_DIGITS:
            if guard_literal_percent and not decoded[i] and (decoded[i + 1] or decoded[i + 2]):
                out_chars.append(text[i])
                out_spans.append(spans[i])
                out_decoded.append(decoded[i])
                i += 1
                continue
            buf = bytearray()
            byte_spans: list[tuple[int, int]] = []
            j = i
            while (
                j + 2 < n
                and text[j] == "%"
                and text[j + 1] in _HEX_DIGITS
                and text[j + 2] in _HEX_DIGITS
            ):
                if (
                    guard_literal_percent
                    and not decoded[j]
                    and (decoded[j + 1] or decoded[j + 2])
                ):
                    break
                buf.append(int(text[j + 1 : j + 3], 16))
                byte_spans.append((spans[j][0], spans[j + 2][1]))
                j += 3
            raw = bytes(buf)
            decoded_chars = raw.decode("utf-8", "replace")
            pos = 0
            for ch in decoded_chars:
                if ch == "\ufffd" and raw[pos : pos + 3] != b"\xef\xbf\xbd":
                    lead = raw[pos]
                    if lead < 0x80 or 0x80 <= lead <= 0xBF or lead in (0xC0, 0xC1) or lead >= 0xF5:
                        width = 1
                    else:
                        try:
                            codecs.utf_8_decode(raw[pos : pos + 4], "strict", True)
                            width = 1
                        except UnicodeDecodeError as exc:
                            width = max(1, exc.end)
                else:
                    code = ord(ch)
                    width = 1 if code < 0x80 else 2 if code < 0x800 else 3 if code < 0x10000 else 4
                out_chars.append(ch)
                out_spans.append((byte_spans[pos][0], byte_spans[pos + width - 1][1]))
                out_decoded.append(True)
                pos += width
            i = j
        else:
            out_chars.append(text[i])
            out_spans.append(spans[i])
            out_decoded.append(decoded[i])
            i += 1
    return "".join(out_chars), out_spans, out_decoded


def _decode_rounds_with_spans(
    text: str, *, guard_literal_percent: bool = False
) -> list[tuple[str, list[tuple[int, int]]]]:
    """Return the raw text and each percent-decoded round (up to four), with raw-text spans."""
    spans = [(i, i + 1) for i in range(len(text))]
    decoded = [False] * len(text)
    rounds: list[tuple[str, list[tuple[int, int]]]] = [(text, spans)]
    current = text
    for _ in range(4):
        if "%" not in current:
            break
        new_text, new_spans, new_decoded = _decode_percent_once_with_spans(
            current, spans, decoded, guard_literal_percent=guard_literal_percent
        )
        if new_text == current:
            break
        current, spans, decoded = new_text, new_spans, new_decoded
        rounds.append((current, spans))
    return rounds


_ALLOWED_ESCAPE_PATTERNS: dict[frozenset[str], re.Pattern[str]] = {}


def _has_allowed_escape(text: str, allowed_chars: frozenset[str]) -> bool:
    pattern = _ALLOWED_ESCAPE_PATTERNS.get(allowed_chars)
    if pattern is None:
        codes = "|".join(
            f"{ord(ch):02X}" for ch in sorted(allowed_chars) if 0 <= ord(ch) < 128
        )
        pattern = re.compile(rf"(?i)%(?:{codes})")
        _ALLOWED_ESCAPE_PATTERNS[allowed_chars] = pattern
    return pattern.search(text) is not None


def _decode_allowed_rounds_with_spans(
    text: str, allowed_chars: frozenset[str]
) -> list[tuple[str, list[tuple[int, int]]]]:
    """Decode only percent escapes whose byte is in `allowed_chars`, char by char.

    This catches a token or PAN whose first characters would be consumed by a neighbouring
    escape when decoding normally (for example `%3chv%5f...`: a normal decoder turns `%3c` into
    `<` and eats the token's `c`, while this pass leaves the non-token `%3c` alone and decodes
    `%5f` to `_`, exposing `chv_...`). It also turns double-encoded letters into characters over
    successive rounds without ever reordering or dropping spans.
    """
    if not _has_allowed_escape(text, allowed_chars):
        return [(text, [(i, i + 1) for i in range(len(text))])]
    spans = [(i, i + 1) for i in range(len(text))]
    rounds: list[tuple[str, list[tuple[int, int]]]] = [(text, spans)]
    current = text
    for _ in range(4):
        if "%" not in current or not _has_allowed_escape(current, allowed_chars):
            break
        out_chars: list[str] = []
        out_spans: list[tuple[int, int]] = []
        i = 0
        n = len(current)
        while i < n:
            if (
                current[i] == "%"
                and i + 2 < n
                and current[i + 1] in _HEX_DIGITS
                and current[i + 2] in _HEX_DIGITS
            ):
                code = int(current[i + 1 : i + 3], 16)
                ch = chr(code)
                if code < 128 and ch in allowed_chars:
                    out_chars.append(ch)
                    out_spans.append((spans[i][0], spans[i + 2][1]))
                    i += 3
                    continue
            out_chars.append(current[i])
            out_spans.append(spans[i])
            i += 1
        new_text = "".join(out_chars)
        if new_text == current:
            break
        current, spans = new_text, out_spans
        rounds.append((current, spans))
    return rounds


def _merge_ranges(matches: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """Merge overlapping raw spans, preferring the replacement of the longer match."""
    if not matches:
        return []
    ordered = sorted(matches, key=lambda item: (item[0], -(item[1] - item[0])))
    merged: list[tuple[int, int, str]] = []
    start, end, replacement = ordered[0]
    for next_start, next_end, next_replacement in ordered[1:]:
        if next_start < end:
            if next_end > end:
                end = next_end
                replacement = next_replacement
        else:
            merged.append((start, end, replacement))
            start, end, replacement = next_start, next_end, next_replacement
    merged.append((start, end, replacement))
    return merged


def _mask_spans(
    text: str,
    pattern: re.Pattern[str],
    replacement: object,
    *,
    need_decode: bool,
    allowed_decode_chars: frozenset[str] = frozenset(),
) -> str:
    """Replace every match in the raw text and each percent-decoded round, in the raw text.

    Matches from all rounds are mapped back to raw spans and the union is masked. Everything
    outside a matched span keeps its original characters (so `%0a` stays `%0a` and cannot forge a
    log line). Searching every round avoids losing a match when decoding consumes the first
    character(s) of a raw token or PAN, or when a prefix contains invalid UTF-8.
    """
    if need_decode and "%" in text:
        rounds = _decode_rounds_with_spans(text)
        # The guard only changes round 2 or later (in round 1 nothing has been decoded yet, so a raw
        # `%` never meets a decoded character), and only while a later round still has a `%`. Skip
        # the duplicate decode work otherwise (for example `10%` followed by many invalid `%80`).
        if len(rounds) > 2 and any("%" in round_text for round_text, _ in rounds[1:]):
            # Round 0 is the raw text already in `rounds`; do not search it again.
            rounds += _decode_rounds_with_spans(text, guard_literal_percent=True)[1:]
        if allowed_decode_chars:
            rounds += _decode_allowed_rounds_with_spans(text, allowed_decode_chars)[1:]
    else:
        rounds = [(text, [(i, i + 1) for i in range(len(text))])]
    matches: list[tuple[int, int, str]] = []
    for search_text, spans in rounds:
        for match in pattern.finditer(search_text):
            if match.end() <= match.start():
                continue
            start = spans[match.start()][0]
            end = spans[match.end() - 1][1]
            if callable(replacement):
                repl = str(replacement(match))
            else:
                repl = str(replacement)
            matches.append((start, end, repl))
    merged = _merge_ranges(matches)
    if not merged:
        return text
    parts: list[str] = []
    cursor = 0
    for start, end, repl in merged:
        if start < cursor:
            continue
        parts.append(text[cursor:start])
        parts.append(repl)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def redact_pans(text: str) -> str:
    """Replace PAN-shaped substrings with `******` plus their last four characters.

    Percent-encoded text (uvicorn logs request paths and queries as sent) is also checked after
    each full decoding round (up to four), so a PAN split by an escape (`ABCDE%31234F`) is caught
    too. Only the matched span is changed; the rest of the line keeps its original encoding.
    """
    return _mask_spans(
        text, _PAN_SHAPED, _mask, need_decode=True, allowed_decode_chars=_PAN_CHARS
    )


_PAN_EXAMPLE = re.compile(
    r"(?i)((?:for example|e\.g\.|expected e\.g\.|example)\s+)ABCDE1234F"
)


def redact_text_keep_example(text: str) -> str:
    """`redact_text`, but keep the made-up example PAN in validation messages."""
    marker = "\x00CHAVANNI_PAN_EXAMPLE\x00"
    protected = _PAN_EXAMPLE.sub(lambda m: m.group(1) + marker, text)
    return redact_text(protected).replace(marker, "ABCDE1234F")



def redact_prans(text: str, *, known_prans: object | None = None) -> str:
    """Mask PRANs named after the word PRAN or registered from the database.

    A bare 12-digit token that is neither after "PRAN" nor a known PRAN is left alone (fund
    folios, timestamps and reference numbers are not PRANs).
    """
    if known_prans is not None:
        saved = set(_KNOWN_PRANS)
        _KNOWN_PRANS.clear()
        register_known_prans(known_prans)
        try:
            out = redact_prans(text)
        finally:
            _KNOWN_PRANS.clear()
            _KNOWN_PRANS.update(saved)
        return out
    known_pattern = _known_pran_pattern()
    lower = text.lower()
    if known_pattern is None and "pran" not in lower:
        return text
    if "%" in text and ("pran" in lower or known_pattern is not None):
        out = _mask_spans(
            text,
            _CONTEXT_PRAN,
            _mask_context_pran_match,
            need_decode=True,
            allowed_decode_chars=_PRAN_CHARS,
        )
        if known_pattern is not None:
            out = _mask_spans(
                out,
                known_pattern,
                _mask_pran_match,
                need_decode=True,
                allowed_decode_chars=_PRAN_CHARS,
            )
        return out
    if "pran" in lower:
        text = _mask_spans(
            text,
            _CONTEXT_PRAN,
            _mask_context_pran_match,
            need_decode=False,
        )
    if known_pattern is not None:
        text = _mask_spans(
            text,
            known_pattern,
            _mask_pran_match,
            need_decode=False,
        )
    return text


_PAN_COMPACT_RE = re.compile(r"[A-Za-z]{5}[0-9]{4}[A-Za-z]")


def _separator_pan_spans(text: str) -> list[tuple[int, int, str]]:
    """PAN-shaped runs after removing spaces and separators (NFKC assumes ASCII forms)."""
    alnum = [(i, ch) for i, ch in enumerate(text) if ch.isascii() and ch.isalnum()]
    out: list[tuple[int, int, str]] = []
    i = 0
    while i <= len(alnum) - 10:
        window = "".join(ch for _idx, ch in alnum[i : i + 10])
        if _PAN_COMPACT_RE.fullmatch(window):
            out.append((alnum[i][0], alnum[i + 9][0] + 1, window))
            i += 10
        else:
            i += 1
    return out


# A PAN that stands on its own. Inside a longer word (some gold bond names) it is not one.
_PAN_WORD = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{5}[0-9]{4}[A-Za-z](?![A-Za-z0-9])")

_KNOWN_PANS: ContextVar[tuple[str, ...]] = ContextVar("known_pans", default=())


@contextmanager
def masking_known_pans(pans: Iterable[str]) -> Iterator[None]:
    """Inside this block `mask_pans_in_text` finds these PANs however they are spelled."""
    token = _KNOWN_PANS.set(tuple(p for p in pans if _PAN_COMPACT_RE.fullmatch(p)))
    try:
        yield
    finally:
        _KNOWN_PANS.reset(token)


def mask_pans_in_text(value: object) -> str:
    """The PAN masker for texts in a file: names, rule sentences and dates.

    It masks the family's own PANs in any spelling, and any other PAN written as one word.
    "Before 1 April 2026 a gold bond" and "Kotak Nifty 1000 G" are ordinary words, so nothing
    else is joined across spaces.
    """
    text = unicodedata.normalize("NFKC", "" if value is None else str(value))
    for pan in _KNOWN_PANS.get():
        spelled = r"[^A-Za-z0-9]{0,3}".join(pan)
        text = re.sub(spelled, "******" + pan[-4:].upper(), text, flags=re.IGNORECASE)
    text = _PAN_WORD.sub(lambda m: "******" + m.group(0)[-4:].upper(), text)
    return redact_prans(redact_pans(text))


def mask_pans_in_filename(value: object, known_pans: Iterable[str] = ()) -> str:
    """The masker for user file names and undo text that repeats them.

    Masks the PANs of the people the app knows in any spelling and every PAN-shaped run, even
    glued inside a longer file name (`idAAAPZ5454Q01011990.csv`).
    """
    with masking_known_pans(known_pans):
        text = mask_pans_in_text(value)
    return _PAN_COMPACT_RE.sub(lambda m: "******" + m.group(0)[-4:].upper(), text)


def mask_pans_in_filename_keep_example(
    value: object, known_pans: Iterable[str] = ()
) -> str:
    """File-name masking for an error message, keeping the allow-listed example PAN."""
    marker = "\x00CHAVANNI_PAN_EXAMPLE\x00"
    protected = _PAN_EXAMPLE.sub(lambda m: m.group(1) + marker, str(value))
    return mask_pans_in_filename(protected, known_pans).replace(marker, "ABCDE1234F")


def mask_pans_in_label(value: object) -> str:
    """The stricter masker for a person's label (part of a file name) and an account number.

    Every run that gives a PAN once spaces and separators are gone is masked. That can hit
    ordinary words, so it is never used for names of shares or for the app's own texts.
    """
    text = mask_pans_in_text(value)
    parts: list[str] = []
    last = 0
    for start, end, compact in _separator_pan_spans(text):
        parts.append(text[last:start])
        parts.append("******" + compact[-4:].upper())
        last = end
    parts.append(text[last:])
    return "".join(parts)


def contains_pan_like(value: object) -> bool:
    """True when raw, spaced, dashed or separator-joined text still looks like a PAN."""
    text = unicodedata.normalize("NFKC", "" if value is None else str(value))
    if _PAN_SHAPED.search(text):
        return True
    compact = "".join(ch for ch in text if ch.isascii() and ch.isalnum())
    return bool(_PAN_COMPACT_RE.search(compact))


def redact_text(text: str) -> str:
    """Everything the log filter hides:  tokens, PAN-shaped text and PRAN-shaped text."""
    return redact_prans(redact_pans(redact_pans(text)))


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, bytes):
        try:
            return redact_text(value.decode("utf-8")).encode("utf-8")
        except UnicodeDecodeError:
            return value
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    # Anything else (exceptions, URLs, paths …) is formatted with %s; redact its text form.
    text = str(value)
    redacted = redact_text(text)
    return value if redacted == text else redacted


class PanRedactingFilter(logging.Filter):
    """Mask PAN-shaped text and  tokens in a record's message, arguments and exception text."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_text(record.msg)
        elif record.msg is not None:
            text = str(record.msg)
            redacted = redact_text(text)
            if redacted != text:
                record.msg = redacted
        args = record.args
        if isinstance(args, tuple):
            # Keep the tuple shape: uvicorn's access formatter unpacks exactly five arguments.
            redacted_args = [_redact_value(a) for a in args]
            if isinstance(record.msg, str):
                # The context word and the value can arrive as separate logging arguments
                # ("PRAN is %s"): mask a 12-character token that sits right after that context.
                arg_idx = 0
                for match in re.finditer(r"%(?:\([^)]+\))?[sdr]", record.msg):
                    if arg_idx >= len(redacted_args):
                        break
                    if re.search(
                        r"(?i)\bpran\b(?:\s+(?:is|number|no\.?|id))?[\s:=#\-]*$",
                        record.msg[: match.start()],
                    ):
                        val = redacted_args[arg_idx]
                        if isinstance(val, str):
                            token = val.strip()
                            if len(token) == 12 and token.isascii() and token.isalnum():
                                redacted_args[arg_idx] = "******" + token[-4:].upper()
                    arg_idx += 1
            record.args = tuple(redacted_args)
        elif isinstance(args, dict):
            record.args = {k: _redact_value(v) for k, v in args.items()}
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact_text(record.exc_text)
        if record.stack_info:
            record.stack_info = redact_text(record.stack_info)
        return True


_FILTER_NAME = "chavanni_pan_redact"


class _LocalhostStartupFilter(logging.Filter):
    """Show a loopback or wildcard bind address as localhost in uvicorn's startup URL."""

    def filter(self, record: logging.LogRecord) -> bool:
        if (
            isinstance(record.msg, str)
            and record.msg.startswith("Uvicorn running on ")
            and isinstance(record.args, tuple)
            and len(record.args) == 3
        ):
            scheme, host, port = record.args
            if host in ("127.0.0.1", "0.0.0.0", "::1", "::"):
                record.args = (scheme, "localhost", port)
                # uvicorn brackets IPv6 hosts ("%s://[%s]:%d"); localhost needs no brackets.
                record.msg = record.msg.replace("[%s]", "%s")
                color = getattr(record, "color_message", None)
                if isinstance(color, str):
                    record.color_message = color.replace("[%s]", "%s")
        return True


def uvicorn_log_config(*, localhost_startup_url: bool = False) -> dict[str, Any]:
    """uvicorn's default log config with the PAN filter on every handler, plus a root handler.

    With `localhost_startup_url`, uvicorn's startup line says `http://localhost:<port>` instead
    of the loopback or wildcard bind address (which cannot be used for passkeys).
    """
    from uvicorn.config import LOGGING_CONFIG

    config = copy.deepcopy(LOGGING_CONFIG)
    config.setdefault("filters", {})[_FILTER_NAME] = {
        "()": "chavanni.core.log_redaction.PanRedactingFilter"
    }
    handlers = config.setdefault("handlers", {})
    handlers.setdefault(
        "chavanni_root",
        {"formatter": "default", "class": "logging.StreamHandler", "stream": "ext://sys.stderr"},
    )
    if localhost_startup_url:
        config["filters"]["chavanni_localhost_startup"] = {
            "()": "chavanni.core.log_redaction._LocalhostStartupFilter"
        }
    for handler in handlers.values():
        names = list(handler.get("filters", []))
        if _FILTER_NAME not in names:
            names.append(_FILTER_NAME)
        if localhost_startup_url and "chavanni_localhost_startup" not in names:
            names.append("chavanni_localhost_startup")
        handler["filters"] = names
    # Application loggers (`chavanni.*`, `httpx`, …) propagate to root; send warnings and above
    # through the same filter instead of Python's unfiltered last-resort handler.
    config["root"] = {"handlers": ["chavanni_root"], "level": "WARNING"}
    return config
