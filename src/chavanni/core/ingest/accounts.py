"""Account and PAN matching shared by the importers, independent of statement format."""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import date

from chavanni.core.account_labels import account_label
from chavanni.core.ingest.models import (
    IngestionError,
    OwnerConflictError,
    ParsedAccount,
    ParsedStatement,
    SharedFolioConfirmationRequired,
    UnconfirmedAccount,
)
from chavanni.core.ledger.quality import (
    folio_parts,
    normalize_dashes,
    normalize_demat_id,
    normalize_folio_key,
)
from chavanni.core.secrets import mask_pan

PAN_RE = re.compile(r"^[A-Z]{5}\d{4}[A-Z]$")
_FOLIO_NUMBER_RE = re.compile(r"^\s*(?:\d{5,}|\d+\s*/\s*\d+)\s*$")
ACCOUNT_NAME_MAX_LENGTH = 100


_INVISIBLE_EXACT = frozenset({0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x3164, 0xFFA0})


_JOINERS = frozenset({"\u200c", "\u200d"})
_INDIC_RANGES = (
    (0x0900, 0x0DFF),  # Devanagari through Sinhala
    (0x1000, 0x109F),  # Myanmar
)
_ARABIC_RANGES = (
    (0x0600, 0x06FF),
    (0x0750, 0x077F),
    (0x08A0, 0x08FF),
    (0xFB50, 0xFDFF),
    (0xFE70, 0xFEFF),
)


def _is_indic_or_arabic_letter(ch: str) -> bool:
    if not ch or unicodedata.category(ch) not in ("Lu", "Ll", "Lt", "Lm", "Lo"):
        return False
    cp = ord(ch)
    return any(lo <= cp <= hi for lo, hi in (*_INDIC_RANGES, *_ARABIC_RANGES))


def _is_invisible_char(ch: str) -> bool:
    if ch in _JOINERS:
        return False
    category = unicodedata.category(ch)
    if category == "Cf":
        return True
    cp = ord(ch)
    if cp in _INVISIBLE_EXACT:
        return True
    if 0x180B <= cp <= 0x180D or 0xFE00 <= cp <= 0xFE0F or 0xE0100 <= cp <= 0xE01EF:
        return True
    return 0xFFF0 <= cp <= 0xFFF8


def account_name_key(value: object) -> str:
    """The compare key of an account name: NFC, no joiners, spaces collapsed, casefolded."""
    text = unicodedata.normalize("NFC", str(value or ""))
    text = "".join(ch for ch in text if ch not in _JOINERS)
    return " ".join(normalize_dashes(text).split()).casefold()


def normalize_account_name(value: object, *, field: str = "Account name") -> str:
    """The one account-name rule for the manual form, Chavanni CSV and the API.

    Leading and trailing whitespace (including a trailing tab, as in a CSV cell) is trimmed.
    Names are NFC-normalized. Dashes such as the non-breaking hyphen count as an ASCII hyphen.
    Invisible characters (zero-width spaces, BOM, bidi controls, variation selectors, combining
    grapheme joiner and Hangul fillers) are removed so names that differ only by them are one
    account; U+200C and U+200D stay between letters of Indic or Arabic scripts, since they
    change how those names are written, and are ignored when two names are compared. Control
    characters are refused with a clear message, a name made only of invisible characters is
    refused, whitespace is collapsed, and the result is at most 100 characters.
    """
    raw = unicodedata.normalize("NFC", str(value or "").strip())
    text_with_dashes = normalize_dashes(raw)
    out: list[str] = []

    def _nearest_letter(text: str, index: int, step: int) -> str:
        i = index + step
        while 0 <= i < len(text) and unicodedata.category(text[i]).startswith("M"):
            i += step
        return text[i] if 0 <= i < len(text) else ""

    for index, ch in enumerate(text_with_dashes):
        if ch in _JOINERS:
            prev_ch = _nearest_letter(text_with_dashes, index, -1)
            next_ch = _nearest_letter(text_with_dashes, index, 1)
            if _is_indic_or_arabic_letter(prev_ch) and _is_indic_or_arabic_letter(next_ch):
                out.append(ch)
            continue
        category = unicodedata.category(ch)
        if _is_invisible_char(ch):
            continue
        if category == "Cc":
            raise IngestionError(f"{field} can't contain control characters.")
        if category == "Cs":
            raise IngestionError(f"{field} can't contain control characters.")
        out.append(ch)
    text = " ".join("".join(out).split())
    if not text:
        if raw:
            raise IngestionError(f"{field} can't contain only invisible characters.")
        return ""
    if len(text) > ACCOUNT_NAME_MAX_LENGTH:
        raise IngestionError(
            f"{field} is too long (max {ACCOUNT_NAME_MAX_LENGTH} characters)."
        )
    return text


def is_depository_number(text: str) -> bool:
    """Whether typed account text is a depository account number (never a folio)."""
    return bool(DEPOSITORY_NUMBER_RE.match(normalize_demat_id(str(text or ""))))


def is_folio_number(text: str) -> bool:
    """Whether typed account text is a folio number: five or more digits, or digits/suffix.

    One person's folio number means one folio whatever institution is typed with it. A shorter
    number, such as "1", is a name like any other.
    """
    return not is_depository_number(text) and bool(_FOLIO_NUMBER_RE.match(str(text or "")))


def account_key(kind: str, institution: str, external_id: str) -> str:
    """The statement-local key of an account: its kind, institution and external number."""
    return f"{kind}:{institution}:{external_id}"


def normalize_folio(folio: str) -> str:
    """Collapse excess whitespace and spaces around '/' in folio numbers."""
    collapsed = " ".join(normalize_dashes(str(folio or "")).split())
    return re.sub(r"\s*/\s*", "/", collapsed).strip()


def clean_pan(val: object, warnings: list[str] | None = None) -> str | None:
    """A valid PAN from a statement, warning about masked or non-standard values."""
    s = str(val or "").strip().upper()
    if not s:
        return None
    if PAN_RE.match(s):
        return s
    if warnings is not None:
        warnings.append(f"Ignored masked or non-standard PAN '{s}' in CAS; confirm PAN manually.")
    return None


def normalize_demat_account(value: str) -> str:
    """Normalize a depository account number, keeping the stripped value when it is empty."""
    return normalize_demat_id(value) or str(value or "").strip()


def _has_account_number(text: str) -> bool:
    """Whether account text is a number, not a name: plain characters with at least eight digits."""
    plain = normalize_dashes(text)
    return plain.isascii() and sum(ch.isdigit() for ch in plain) >= 8


def normalize_reported_account(kind: str, external_id: str) -> str:
    """Normalize a parsed account number the way account matching compares it."""
    if kind == "demat" and _has_account_number(external_id):
        return normalize_demat_id(external_id)
    return external_id


def _same_typed_account(kind: str, own: str, typed: str) -> str | None:
    """"exact" or "similar" when typed text means the account stored as `own`, else None.

    A name is compared as text. Only numbers are compared without separators: folio numbers, and
    account numbers with at least eight digits. "similar" is a number equal only after dropping
    leading zeros.
    """
    if account_name_key(own) == account_name_key(typed):
        return "exact"
    if kind == "mf_folio":
        parts = folio_parts(normalize_folio(own))
        if parts is None or parts != folio_parts(normalize_folio(typed)):
            return None
        return "exact" if normalize_folio_key(own) == normalize_folio_key(typed) else "similar"
    if not (_has_account_number(own) and _has_account_number(typed)):
        return None
    own_number, typed_number = normalize_demat_id(own), normalize_demat_id(typed)
    if own_number == typed_number:
        return "exact"
    return "similar" if own_number.lstrip("0") == typed_number.lstrip("0") else None


def broker_external_id(client_id: str | None, *, prefix: str, fallback: str) -> str:
    """The external account id of a broker statement with or without a client id."""
    return f"{prefix}-{client_id}" if client_id else fallback


def _first_isin(file_isins: object) -> str | None:
    if isinstance(file_isins, str):
        return file_isins.strip().upper() or None
    try:
        for value in file_isins or ():  # type: ignore[union-attr]
            text = str(value or "").strip().upper()
            if text:
                return text
    except TypeError:
        pass
    return None


def manual_account_identity(
    *,
    pan: str | None,
    account: str,
    inst_kind: str,
    institution: str,
    inst_isin: str | None = None,
) -> tuple[str, str, str]:
    """(kind, institution, external_id) for one row of a universal CSV."""
    account = normalize_account_name(account)
    if inst_kind.strip().lower() == "mutual_fund" and is_folio_number(account):
        folio_ext = normalize_folio(account)
        fund_house = institution.strip() or "Mutual Fund"
        return "mf_folio", fund_house, folio_ext
    ext_acc = account or ("MANUAL" if not pan else f"MANUAL-{pan[-4:]}")
    kind_low = inst_kind.strip().lower()
    custom_no_isin = kind_low == "custom" and not str(inst_isin or "").strip()
    fixed_income_kind = kind_low in ("epf", "ppf") or custom_no_isin
    # A custom asset WITH an ISIN is a demat security: it lives in the same kind of account as
    # a share, so broker trades and depository statements are matched for it.
    inst = institution or ("Manual" if fixed_income_kind else "Broker")
    acc_kind = "fixed_income" if fixed_income_kind else "demat"
    ext_acc = normalize_reported_account(acc_kind, ext_acc)
    return acc_kind, inst, ext_acc


def manual_entry_account(
    *,
    pan: str,
    inst_kind: str,
    institution: str,
    external_id: str | None,
    inst_isin: str | None = None,
) -> ParsedAccount:
    """The parsed account identity of a manual entry, built like a Chavanni CSV row."""
    clean_pan = str(pan or "").strip().upper()
    acc_kind, inst, ext = manual_account_identity(
        pan=clean_pan or None,
        account=str(external_id or ""),
        inst_kind=inst_kind,
        institution=" ".join(institution.split()),
        inst_isin=inst_isin,
    )
    return ParsedAccount(
        account_key=f"{account_key(acc_kind, inst, ext)}@{clean_pan}",
        kind=acc_kind,
        institution=inst,
        external_id=ext,
        detected_pan=clean_pan or None,
    )


def _manual_account_kinds(inst_kind: str, inst_isin: str | None = None) -> tuple[str, ...]:
    """The kinds of account an asset can be entered in by hand."""
    kind = inst_kind.strip().lower()
    if kind in ("epf", "ppf"):
        return ("fixed_income",)
    if kind == "custom":
        return ("demat", "broker") if str(inst_isin or "").strip() else ("fixed_income",)
    return ("mf_folio", "demat", "broker") if kind == "mutual_fund" else ("demat", "broker")


def _chosen_manual_account(
    conn: sqlite3.Connection,
    account_id: int,
    pan: str,
    inst_kind: str,
    inst_isin: str | None = None,
) -> object:
    """The account picked from the list, if this person can enter this asset there."""
    row = conn.execute(
        "SELECT * FROM accounts WHERE id = ? AND status = 'active'", (int(account_id),)
    ).fetchone()
    if row is None:
        raise IngestionError("That account was not found. Pick another one.")
    if str(row["owner_pan"] or "").strip().upper() != pan:
        raise IngestionError("That account doesn't belong to the chosen PAN.")
    if row["kind"] not in _manual_account_kinds(inst_kind, inst_isin):
        raise IngestionError("That account can't hold this kind of asset. Pick another one.")
    return row


def _institution_key(value: object) -> str:
    return account_name_key(value)


def _own_manual_account_by_name(
    conn: sqlite3.Connection,
    name: str,
    pan: str,
    inst_kind: str,
    isins: object,
    planned_accounts: list[dict[str, object]] | None = None,
    *,
    institution: str = "",
    inst_isin: str | None = None,
) -> object | None:
    """This person's account carrying this typed text, respecting a given institution.

    A depository number is never a folio and matches the person's depository account by
    number whatever institution it was kept under. A real folio number keeps the fund-house
    matching. Any other account name is looked up by institution when the row names one, and
    by name alone when it does not. An exact match wins; only when no exact account exists
    does a match after normalising leading zeros ask the user to pick one. Used by both hand
    entries and Chavanni CSV rows.
    """
    typed = " ".join(str(name or "").split())
    typed_depository = is_depository_number(typed)
    typed_folio = is_folio_number(typed)
    wanted_institution = _institution_key(institution)
    is_mf = inst_kind.strip().lower() == "mutual_fund"
    prefixes = _fund_prefixes(isins)
    found: list[tuple[object, bool]] = []
    for kind in _manual_account_kinds(inst_kind, inst_isin):
        for row in _active_rows(conn, kind, planned_accounts):
            if str(row["owner_pan"] or "").strip().upper() != pan:
                continue
            own = str(row["external_id"] or "").strip()
            row_kind = str(row["kind"])
            if row_kind == "mf_folio" and typed_depository:
                continue
            same = _same_typed_account(row_kind, own, typed)
            if same is None:
                continue
            if (
                is_mf
                and row_kind != "mf_folio"
                and prefixes
                and typed_folio
                and same == "exact"
            ):
                row_prefixes = _account_fund_prefixes(conn, row)
                # A share account with only shares/ETFs is not a fund folio for this number;
                # a broker account that does hold funds stays a choice the person is asked about.
                if not (row_prefixes & prefixes) and not any(
                    prefix.startswith("INF") for prefix in row_prefixes
                ):
                    continue
            if (
                not typed_depository
                and not typed_folio
                and wanted_institution
                and _institution_key(row["institution"]) != wanted_institution
            ):
                continue
            found.append((row, same == "exact"))
    exact_rows = [row for row, exact in found if exact]
    if exact_rows:
        rows = exact_rows
        if len(rows) > 1 and is_mf:
            same_house = [row for row in rows if _same_fund_house(conn, row, prefixes)]
            if len(same_house) == 1:
                return same_house[0]
        if len(rows) > 1:
            labels = ", ".join(
                account_label(row["institution"], row["external_id"], row["kind"])
                for row in rows
            )
            raise IngestionError(
                f"PAN {mask_pan(pan)} has more than one account called {name} ({labels}). "
                "Pick the right one from the list of accounts."
            )
        row = rows[0]
        if (
            is_mf
            and row["kind"] == "mf_folio"
            and prefixes
            and (account_prefixes := _account_fund_prefixes(conn, row))
            and not (account_prefixes & prefixes)
        ):
            return None
        return row
    similar = [row for row, _exact in found]
    if is_mf and prefixes:
        similar = [
            row
            for row in similar
            if not (
                row["kind"] == "mf_folio"
                and (account_prefixes := _account_fund_prefixes(conn, row))
                and not (account_prefixes & prefixes)
            )
        ]
    if similar:
        labels = ", ".join(
            account_label(row["institution"], row["external_id"], row["kind"])
            for row in similar
        )
        raise IngestionError(
            f"PAN {mask_pan(pan)} has an account with a similar number ({labels}). "
            "Pick the right one from the list of accounts, or type its exact number."
        )
    return None


def resolve_typed_account(
    conn: sqlite3.Connection,
    *,
    pan: str,
    inst_kind: str,
    institution: str = "",
    external_id: str | None = None,
    file_isins: object = None,
    inst_isin: str | None = None,
    planned_accounts: list[dict[str, object]] | None = None,
) -> tuple[ParsedAccount, object | None]:
    """The account identity for typed text and the person's matching existing account.

    One rule for hand entries and Chavanni CSV rows: depository numbers are never folios;
    a folio number keeps fund-house matching; any other name with an institution matches only
    that institution (a new account otherwise), and without one it is looked up by name alone.
    """
    clean_pan = str(pan or "").strip().upper()
    if inst_isin is None:
        inst_isin = _first_isin(file_isins)
    acc = manual_entry_account(
        pan=clean_pan,
        inst_kind=inst_kind,
        institution=institution,
        external_id=external_id,
        inst_isin=inst_isin,
    )
    typed = normalize_account_name(external_id)
    if (
        typed
        and (not institution.strip() or inst_kind.strip().lower() == "mutual_fund")
    ):
        own = _own_manual_account_by_name(
            conn,
            typed,
            clean_pan,
            inst_kind,
            file_isins,
            planned_accounts,
            institution=institution,
            inst_isin=inst_isin,
        )
        if own is not None:
            return (
                replace(
                    acc,
                    kind=str(own["kind"]),
                    institution=str(own["institution"]),
                    external_id=str(own["external_id"]),
                ),
                own,
            )
    return acc, None


def resolve_manual_account(
    conn: sqlite3.Connection,
    *,
    pan: str,
    inst_kind: str,
    institution: str = "",
    external_id: str | None = None,
    account_id: int | None = None,
    file_isins: object = None,
    inst_isin: str | None = None,
    now: str,
    create: bool = True,
    confirm_shared_folio: bool = False,
) -> tuple[ParsedAccount, object | None]:
    """Resolve (and by default create) the account of a manual entry by the file rule.

    Built on `manual_account_identity()` and `resolve_account()`, so every manual writer (trades,
    EPF, PPF, SGB, bonds, etc.) follows the same made-up-name, real-number and joint-holder
    rules as files. Only the rule for a changed owner differs: the user chose this PAN, so an
    account that now belongs to somebody else is refused, whoever an earlier file named. The
    form doesn't ask for the institution: a folio, a depository number or the name of one of this
    person's accounts is matched without it, and a new account gets the one a file without an
    institution gets. `account_id` is an account picked from the list.
    """
    clean_pan = str(pan or "").strip().upper()
    if not clean_pan:
        raise IngestionError("A PAN is required for a manual entry.")
    if inst_isin is None:
        inst_isin = _first_isin(file_isins)
    chosen: object | None = None
    if account_id is not None:
        chosen = _chosen_manual_account(
            conn, account_id, clean_pan, inst_kind, inst_isin
        )
        institution, external_id = str(chosen["institution"]), str(chosen["external_id"])
    if chosen is not None:
        acc = manual_entry_account(
            pan=clean_pan,
            inst_kind=inst_kind,
            institution=institution,
            external_id=external_id,
                inst_isin=inst_isin,
        )
        acc = replace(
            acc,
            kind=str(chosen["kind"]),
            institution=str(chosen["institution"]),
            external_id=str(chosen["external_id"]),
        )
    else:
        acc, chosen = resolve_typed_account(
            conn,
            pan=clean_pan,
            inst_kind=inst_kind,
            institution=institution,
            external_id=external_id,
                file_isins=file_isins,
            inst_isin=inst_isin,
        )
    if chosen is not None:
        return acc, chosen
    resolved, row = resolve_account(
        conn,
        acc,
        clean_pan,
        source_kind="manual",
        file_isins=file_isins,
        confirm_shared_folio=confirm_shared_folio,
    )
    if row is None:
        if not create:
            return resolved, None
        cur = conn.execute(
            """
            INSERT INTO accounts (
                kind, institution, external_id, owner_pan, holding_pattern,
                owner_confirmed_at, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'active', ?)
            """,
            (
                resolved.kind,
                resolved.institution,
                resolved.external_id,
                clean_pan,
                resolved.holding_pattern or "single",
                now,
                now,
            ),
        )
        row = conn.execute(
            "SELECT * FROM accounts WHERE id = ?", (int(cur.lastrowid),)
        ).fetchone()
    elif row["owner_pan"] is None and create:
        conn.execute(
            "UPDATE accounts SET owner_pan = ?, owner_confirmed_at = ? WHERE id = ?",
            (clean_pan, now, int(row["id"])),
        )
        row = conn.execute(
            "SELECT * FROM accounts WHERE id = ?", (int(row["id"]),)
        ).fetchone()
    return resolved, row


def merge_folio_account(
    prev: ParsedAccount,
    *,
    detected_pan: str | None,
    holding_pattern: str,
    holder_names: tuple[str, ...],
    holder_pans: tuple[str, ...] = (),
    coverage_start: date | None,
    coverage_end: date | None,
) -> ParsedAccount:
    """Merge a second line of the same folio in one CAS statement."""
    merged_holders = tuple(dict.fromkeys([*prev.holder_names, *holder_names]))
    merged_pans = tuple(dict.fromkeys([*prev.holder_pans, *holder_pans]))
    return ParsedAccount(
        account_key=prev.account_key,
        kind=prev.kind,
        institution=prev.institution,
        external_id=prev.external_id,
        detected_pan=prev.detected_pan or detected_pan,
        holding_pattern=(
            "joint" if ("joint" in (prev.holding_pattern, holding_pattern)) else "single"
        ),
        holder_names=merged_holders,
        holder_pans=merged_pans,
        coverage_start=prev.coverage_start or coverage_start,
        coverage_end=prev.coverage_end or coverage_end,
        listing_complete=prev.listing_complete,
    )


def split_folio(ext_id: str) -> tuple[str, str]:
    norm = normalize_folio(ext_id).upper()
    if "/" in norm:
        base_raw, suffix_raw = norm.split("/", 1)
    else:
        base_raw, suffix_raw = norm, ""
    base = base_raw.strip().lstrip("0") or base_raw.strip()
    suf = suffix_raw.strip().lstrip("0")
    return base, suf


def amc_first_token(inst: str) -> str:
    tokens = [t for t in inst.strip().lower().split() if t]
    return tokens[0] if tokens else ""


def preferred_folio_external(old: str, new: str) -> str:
    """A deterministic label when a no-suffix and a full folio (or their zero-padded forms) merge."""
    op = folio_parts(old)
    np = folio_parts(new)
    if op is None or np is None:
        return old
    if op[1] and not np[1]:
        return old
    if np[1] and not op[1]:
        return new
    if op[1] == "" and np[1] == "" and op[0] == np[0]:
        return np[0]
    return old


# "Mutual Fund (111Q)": a second person's folio whose number another person already has at a fund
# house that no file named. The folio number itself stays as printed.
_OWN_HOUSE_RE = re.compile(r"\s\([A-Z0-9]{4}(?:-\d+)?\)$")


def is_unnamed_fund_house(institution: str | None) -> bool:
    """Whether a folio's institution says nothing about its fund house."""
    name = _OWN_HOUSE_RE.sub("", str(institution or "").strip())
    return name.lower() in {"", "mutual fund", "unknown"}


def preferred_institution(old: str, new: str) -> str:
    if is_unnamed_fund_house(old) and not is_unnamed_fund_house(new):
        return new
    return old


def clean_confirmations(pan_confirmations: Mapping[str, str] | None) -> dict[str, str]:
    confirmations = {
        str(k): str(v).strip().upper()
        for k, v in (pan_confirmations or {}).items()
        if str(v).strip()
    }
    for acc_k, pan_val in confirmations.items():
        if not PAN_RE.match(pan_val):
            raise IngestionError(
                f"Invalid PAN format '{mask_pan(pan_val)}' for {acc_k}. "
                "Enter a valid PAN, for example ABCDE1234F."
            )
    return confirmations


def _prefer_owner(
    candidates: list[object], detected_pan: str | None
) -> object | None:
    """Choose the candidate of the named PAN first; lookup itself spans all people."""
    if not candidates:
        return None
    if detected_pan:
        for cand in candidates:
            if cand["owner_pan"] == detected_pan:
                return cand
    return candidates[0]


def _active_rows(
    conn: sqlite3.Connection,
    kind: str,
    planned_accounts: list[dict[str, object]] | None = None,
) -> list[object]:
    rows: list[object] = list(
        conn.execute(
            "SELECT * FROM accounts WHERE kind = ? AND status = 'active' ORDER BY id",
            (kind,),
        ).fetchall()
    )
    for row in planned_accounts or []:
        if row.get("kind") == kind and row.get("status", "active") == "active":
            rows.append(row)
    return rows


def _find_exact_account(
    conn: sqlite3.Connection,
    acc: ParsedAccount,
    planned_accounts: list[dict[str, object]] | None = None,
) -> object | None:
    row = conn.execute(
        """
        SELECT * FROM accounts
        WHERE kind = ? AND institution = ? AND external_id = ? AND status = 'active'
        """,
        (acc.kind, acc.institution, acc.external_id),
    ).fetchone()
    if row is not None:
        return row
    inst_key = account_name_key(acc.institution)
    ext_key = account_name_key(acc.external_id)
    for cand in _active_rows(conn, acc.kind, planned_accounts):
        if (
            account_name_key(cand["institution"]) == inst_key
            and account_name_key(cand["external_id"]) == ext_key
        ):
            return cand
    return None


def _fund_prefixes(isins: object) -> set[str]:
    return {
        str(isin).strip().upper()[:7]
        for isin in (isins or ())
        if len(str(isin).strip()) >= 7
    }


def _account_fund_prefixes(
    conn: sqlite3.Connection, candidate: object
) -> set[str]:
    if int(candidate["id"]) < 0:
        return set(candidate.get("fund_prefixes") or ())
    rows = conn.execute(
        """
        SELECT DISTINCT i.isin
        FROM ledger_events le JOIN instruments i ON i.id = le.instrument_id
        WHERE le.account_id = ? AND i.isin IS NOT NULL
        UNION
        SELECT DISTINCT i.isin
        FROM statement_snapshots s JOIN instruments i ON i.id = s.instrument_id
        WHERE s.account_id = ? AND i.isin IS NOT NULL
        """,
        (int(candidate["id"]), int(candidate["id"])),
    ).fetchall()
    return _fund_prefixes(str(r[0]) for r in rows if r[0])


def _same_fund_house(
    conn: sqlite3.Connection, candidate: object, file_prefixes: set[str]
) -> bool:
    if not file_prefixes:
        return False
    return bool(file_prefixes & _account_fund_prefixes(conn, candidate))


def _find_folio_account(
    conn: sqlite3.Connection,
    acc: ParsedAccount,
    *,
    person_pan: str | None,
    file_isins: object,
    planned_accounts: list[dict[str, object]] | None,
    manual: bool = False,
) -> object | None:
    parts = folio_parts(acc.external_id)
    amc_tok = amc_first_token(acc.institution)
    is_acc_generic = is_unnamed_fund_house(acc.institution)
    file_prefixes = _fund_prefixes(file_isins)
    wanted_pan = (person_pan or acc.detected_pan or "").upper() or None
    eligible: list[object] = []
    for cand in _active_rows(conn, "mf_folio", planned_accounts):
        cand_tok = amc_first_token(str(cand["institution"] or ""))
        is_cand_generic = is_unnamed_fund_house(cand["institution"])
        if not (is_acc_generic or is_cand_generic or (amc_tok and cand_tok == amc_tok)):
            continue
        cand_parts = folio_parts(str(cand["external_id"] or ""))
        if parts is None:
            if cand_parts is not None:
                continue
        elif cand_parts != parts:
            continue
        owner = cand["owner_pan"]
        owner_up = str(owner).strip().upper() if owner else None
        if (
            manual
            and wanted_pan
            and owner_up == wanted_pan
            and file_prefixes
            and (cand_prefixes := _account_fund_prefixes(conn, cand))
            and not (cand_prefixes & file_prefixes)
        ):
            # A person's own folio is only used for an ISIN of its fund house.
            continue
        if (
            wanted_pan
            and owner_up
            and owner_up != wanted_pan
            and (is_acc_generic or is_cand_generic)
            and not (cand["holding_pattern"] == "joint" and acc.holding_pattern == "joint")
            and not _same_fund_house(conn, cand, file_prefixes)
            and not _account_named_by_earlier_import(conn, int(cand["id"]), wanted_pan)
        ):
            # The same folio number at two fund houses is a different folio.
            continue
        eligible.append(cand)
    if len(eligible) > 1 and file_prefixes:
        same_house = [cand for cand in eligible if _same_fund_house(conn, cand, file_prefixes)]
        if same_house:
            eligible = same_house
    return _prefer_owner(eligible, wanted_pan)


def find_existing_account(
    conn: sqlite3.Connection,
    acc: ParsedAccount,
    *,
    person_pan: str | None = None,
    file_isins: object = None,
    planned_accounts: list[dict[str, object]] | None = None,
    manual: bool = False,
) -> object | None:
    """The active account with this kind, institution and number/name, whoever owns it.

    Resolving what to do when it belongs to another person is `resolve_account`'s job.
    """
    if acc.kind == "mf_folio":
        return _find_folio_account(
            conn,
            acc,
            person_pan=person_pan,
            file_isins=file_isins,
            planned_accounts=planned_accounts,
            manual=manual,
        )

    row = _find_exact_account(conn, acc, planned_accounts)
    if row is not None:
        return row

    if acc.kind in ("demat", "broker"):
        wanted = normalize_demat_id(acc.external_id)
        if wanted and DEPOSITORY_NUMBER_RE.match(wanted):
            # A depository number is a real account number whatever institution it was kept
            # under (for example "Zerodha · 1208..." from a CSV).
            matches = [
                cand
                for kind in ("demat", "broker")
                for cand in _active_rows(conn, kind, planned_accounts)
                if normalize_demat_id(str(cand["external_id"] or "")) == wanted
            ]
            found = _prefer_owner(matches, person_pan or acc.detected_pan)
            if found is not None:
                return found
        elif acc.institution in ("CDSL", "NSDL"):
            if wanted:
                matches = [
                    cand
                    for cand in _active_rows(conn, acc.kind, planned_accounts)
                    if cand["institution"] in ("CDSL", "NSDL")
                    and normalize_demat_id(str(cand["external_id"] or "")) == wanted
                ]
                found = _prefer_owner(matches, person_pan or acc.detected_pan)
                if found is not None:
                    return found
    return None


def _sqlite_id(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, float):
        if not value.is_integer():
            return None
        number = int(value)
    else:
        return None
    if not -(1 << 63) <= number <= (1 << 63) - 1:
        return None
    return number


def clean_account_overrides(
    conn: sqlite3.Connection, account_overrides: Mapping[str, int] | None
) -> dict[str, int]:
    """Validate the account-link overrides once for preview and commit."""
    cleaned: dict[str, int] = {}
    for acc_k, target_id in (account_overrides or {}).items():
        if target_id is None:
            continue
        tid = _sqlite_id(target_id)
        if tid is None:
            raise IngestionError(f"Invalid account override id {target_id} for {acc_k}.")
        row = conn.execute(
            "SELECT id FROM accounts WHERE id = ? AND status = 'active'", (tid,)
        ).fetchone()
        if row is None:
            raise IngestionError(f"Invalid account override id {tid} for {acc_k}.")
        cleaned[str(acc_k)] = tid
    return cleaned


def validate_linked_account_pans(
    conn: sqlite3.Connection,
    accounts: list[ParsedAccount],
    overrides: Mapping[str, int],
    confirmations: Mapping[str, str] | None = None,
) -> None:
    """A file that names a PAN can't be linked to an account of another person."""
    by_key = {acc.account_key: acc for acc in accounts}
    for acc_key, target_id in overrides.items():
        acc = by_key.get(acc_key)
        if acc is None:
            continue
        row = conn.execute(
            "SELECT owner_pan, institution, external_id, kind, holding_pattern "
            "FROM accounts WHERE id = ?",
            (target_id,),
        ).fetchone()
        if row is None or row["owner_pan"] is None:
            continue
        target_pan = str(row["owner_pan"]).strip().upper()
        statement_holders = {
            str(p).strip().upper() for p in (acc.holder_pans or ()) if str(p).strip()
        }
        # The PAN in the file counts even when the request sends another one for the account.
        for named_pan, source in (
            (acc.detected_pan, "The file names PAN"),
            ((confirmations or {}).get(acc_key), "You chose PAN"),
        ):
            named_up = named_pan.strip().upper() if named_pan else ""
            if named_pan and named_up != target_pan:
                if (
                    acc.holding_pattern == "joint"
                    and named_up in statement_holders
                    and target_pan in statement_holders
                ):
                    continue
                raise IngestionError(
                    f"{source} {mask_pan(named_pan)}, but the linked account "
                    f"{account_label(row['institution'], row['external_id'], row['kind'])} belongs to PAN "
                    f"{mask_pan(target_pan)}. Link an account of the same person."
                )


REAL_STATEMENT_SOURCES = frozenset(
    {"cas_cams", "cas_kfintech", "cas_cdsl", "cas_nsdl", "cdsl_dpc9"}
)
PLACEHOLDER_ACCOUNT_NAMES = frozenset(
    {"SOA-MF", "SOAMF", "DEMAT", "CDSL-DEMAT", "ZERODHA-PRIMARY", "MANUAL"}
)
DEPOSITORY_NUMBER_RE = re.compile(r"^(?:\d{16}|IN[A-Z0-9]{14})$")


def _is_placeholder_account_name(value: object) -> bool:
    text = str(value or "").strip().upper()
    if text in PLACEHOLDER_ACCOUNT_NAMES:
        return True
    compact = re.sub(r"[\s/\-]+", "", text)
    if compact == "SOAMF" or compact.startswith("SOAMF"):
        return True
    if text.startswith("MANUAL-"):
        return True
    return False


def _account_has_real_statement(conn: sqlite3.Connection, account_id: int) -> bool:
    marks = ",".join("?" for _ in REAL_STATEMENT_SOURCES)
    sources = tuple(REAL_STATEMENT_SOURCES)
    found = conn.execute(
        f"""
        SELECT 1 FROM import_file_coverage c JOIN import_files f ON f.id = c.import_file_id
        WHERE c.account_id = ? AND f.source_kind IN ({marks})
        UNION ALL
        SELECT 1 FROM ledger_events le
        WHERE le.account_id = ? AND le.source_kind IN ({marks})
        LIMIT 1
        """,
        (account_id, *sources, account_id, *sources),
    ).fetchone()
    return found is not None


def _is_real_account_number(
    conn: sqlite3.Connection, acc: ParsedAccount, row: object | None
) -> bool:
    if _is_placeholder_account_name(acc.external_id):
        return False
    if row is not None and _is_placeholder_account_name(row["external_id"]):
        return False
    text = str(acc.external_id or "").strip().upper()
    if acc.kind in ("demat", "broker"):
        compact = normalize_demat_id(text)
        if DEPOSITORY_NUMBER_RE.match(compact):
            return True
    if row is not None and int(row["id"]) > 0:
        if _account_has_real_statement(conn, int(row["id"])):
            return True
    return False


def _account_named_by_earlier_import(
    conn: sqlite3.Connection, account_id: int, pan: str | None
) -> bool:
    """Whether a still-committed import filed this account and named this PAN for it.

    The file may have named the PAN or the user may have chosen it on that import. This is how a
    real folio or demat whose owner was changed on purpose in Settings keeps working.
    """
    if not pan:
        return False
    wanted = pan.strip().upper()
    rows = conn.execute(
        """
        SELECT c.content FROM import_commits c
        JOIN import_files f ON f.id = c.import_file_id
        WHERE f.status = 'committed' ORDER BY c.seq DESC
        """
    ).fetchall()
    for r in rows:
        try:
            content = json.loads(r["content"])
        except (TypeError, ValueError):
            continue
        if not isinstance(content, dict):
            continue
        account_ids = content.get("account_ids") or {}
        statement = content.get("statement") or {}
        accounts = {
            str(a.get("account_key")): a
            for a in statement.get("accounts") or []
            if isinstance(a, dict)
        }
        confirmations = content.get("confirmations") or {}
        for key, target in account_ids.items():
            try:
                if int(target) != int(account_id):
                    continue
            except (TypeError, ValueError):
                continue
            acc_data = accounts.get(str(key)) or {}
            detected = str(acc_data.get("detected_pan") or "").strip().upper()
            chosen = str(confirmations.get(key) or "").strip().upper()
            if detected == wanted or chosen == wanted:
                return True
    return False


def _account_holder_pans(
    conn: sqlite3.Connection, account_id: int, row: object | None = None
) -> tuple[str, ...]:
    """Every PAN known to be a holder of an account, from the account and its live imports."""
    found: list[str] = []
    if row is None:
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (int(account_id),)).fetchone()
    if row is not None and row["owner_pan"]:
        found.append(str(row["owner_pan"]).strip().upper())
    rows = conn.execute(
        """
        SELECT c.content FROM import_commits c
        JOIN import_files f ON f.id = c.import_file_id
        WHERE f.status = 'committed'
        """
    ).fetchall()
    for r in rows:
        try:
            content = json.loads(r["content"])
        except (TypeError, ValueError):
            continue
        if not isinstance(content, dict):
            continue
        account_ids = content.get("account_ids") or {}
        statement = content.get("statement") or {}
        accounts = {
            str(a.get("account_key")): a
            for a in statement.get("accounts") or []
            if isinstance(a, dict)
        }
        confirmations = content.get("confirmations") or {}
        for key, target in account_ids.items():
            try:
                if int(target) != int(account_id):
                    continue
            except (TypeError, ValueError):
                continue
            data = accounts.get(str(key)) or {}
            for value in (
                data.get("detected_pan"),
                *(data.get("holder_pans") or ()),
                confirmations.get(str(key)),
            ):
                text = str(value or "").strip().upper()
                if text:
                    found.append(text)
    return tuple(dict.fromkeys(found))


def _owner_refusal_message(
    row: object, person_pan: str, *, manual: bool = False, user_chosen: bool = False
) -> str:
    owner = mask_pan(str(row["owner_pan"] or "").strip().upper())
    label = account_label(row["institution"], row["external_id"], row["kind"])
    if manual:
        return (
            f"Account {label} belongs to PAN {owner}, but this entry is for PAN "
            f"{mask_pan(person_pan)}. Choose the other PAN or another account, or change the "
            "account's owner in Settings."
        )
    source = "you chose" if user_chosen else "the file names"
    return (
        f"Account {label} belongs to PAN {owner}, but {source} PAN "
        f"{mask_pan(person_pan)}. You can change the account's owner in Settings, "
        "or choose the right file."
    )


def _own_account_for_pan(
    conn: sqlite3.Connection,
    acc: ParsedAccount,
    person_pan: str,
    planned_accounts: list[dict[str, object]] | None = None,
) -> tuple[ParsedAccount, object | None]:
    """The next free account name for this person, built from the existing ZERODHA-<last 4> rule.

    The second person's account is `<name>-<last 4 of the PAN>` (the Zerodha fallback is
    ZERODHA-<last 4>, as before). If a third person has the same last four characters, the next
    free number is added after it. A later file of the same person finds that account again.
    """
    base = acc.external_id
    if (
        acc.kind == "demat"
        and acc.institution == "Zerodha"
        and base == "ZERODHA-PRIMARY"
    ):
        base = "ZERODHA"
    suffix = person_pan[-4:]
    number = 1
    while True:
        candidate = f"{base}-{suffix}" if number == 1 else f"{base}-{suffix}-{number}"
        candidate_acc = replace(acc, external_id=candidate)
        row = _find_exact_account(conn, candidate_acc, planned_accounts)
        if row is None or not row["owner_pan"] or row["owner_pan"] == person_pan:
            return candidate_acc, row
        number += 1


def _own_folio_for_pan(
    conn: sqlite3.Connection,
    acc: ParsedAccount,
    person_pan: str,
    planned_accounts: list[dict[str, object]] | None = None,
) -> ParsedAccount:
    """A free place for a folio whose number another person has at another, unnamed fund house.

    `_find_folio_account` finds it again by its number, so the number stays as printed.
    """
    number = 1
    while True:
        tag = person_pan[-4:] if number == 1 else f"{person_pan[-4:]}-{number}"
        own = replace(acc, institution=f"{acc.institution} ({tag})")
        if _find_exact_account(conn, own, planned_accounts) is None:
            return own
        number += 1


def resolve_account(
    conn: sqlite3.Connection,
    acc: ParsedAccount,
    confirmed_pan: str | None,
    *,
    source_kind: str | None = None,
    preview: bool = False,
    file_isins: object = None,
    planned_accounts: list[dict[str, object]] | None = None,
    account_warnings: list[str] | None = None,
    holder_warnings: list[str] | None = None,
    allow_conflict: bool = False,
    inst_kind: str | None = None,
    confirm_shared_folio: bool = False,
) -> tuple[ParsedAccount, object | None]:
    """The account a statement account is filed under, and its row if it exists yet.

    The one place that chooses: the preview shows the rows of this account and the commit
    writes to it. Made-up account names (including parser placeholders) held by another PAN go
    to an account of this person. A real folio or depository number held by another person
    keeps joint accounts working, and for files accounts whose owner was changed after an earlier
    file named this person; a single holder is refused otherwise.
    """
    manual = source_kind == "manual"
    chosen = confirmed_pan.strip().upper() if confirmed_pan else None
    detected = acc.detected_pan.strip().upper() if acc.detected_pan else None
    person_pan = chosen or detected
    user_chosen = bool(chosen and chosen != (detected or ""))
    if (
        source_kind == "chavanni_csv"
        and (inst_kind or "").strip().lower() == "mutual_fund"
        and person_pan
        and str(acc.external_id or "").strip()
    ):
        typed_theirs, own = resolve_typed_account(
            conn,
            pan=person_pan,
            inst_kind="mutual_fund",
            institution="" if acc.institution == "Broker" else acc.institution,
            external_id=acc.external_id,
            file_isins=file_isins,
            planned_accounts=planned_accounts,
        )
        if own is not None:
            return typed_theirs, own
    row = find_existing_account(
        conn,
        acc,
        person_pan=person_pan,
        file_isins=file_isins,
        planned_accounts=planned_accounts,
        manual=manual,
    )
    if row is not None and row["owner_pan"] and person_pan:
        owner_pan = str(row["owner_pan"]).strip().upper()
        if owner_pan != person_pan:
            if row["holding_pattern"] == "joint" or acc.holding_pattern == "joint":
                holders = _account_holder_pans(conn, int(row["id"]), row)
                if person_pan not in holders:
                    label = account_label(
                        row["institution"], row["external_id"], row["kind"]
                    )
                    if manual and len(holders) <= 1:
                        if row["kind"] == "mf_folio":
                            # A folio a second person made joint by hand: ask them to confirm it again.
                            pass
                        else:
                            # No PAN is known for the other holder, so behave as main did.
                            return acc, row
                    elif manual:
                        holder_text = ", ".join(mask_pan(p) for p in holders)
                        raise IngestionError(
                            f"Account {label} is a joint account of PAN {holder_text}; "
                            f"PAN {mask_pan(person_pan)} is not a holder. A joint account "
                            "can only be entered by its holders."
                        )
                    else:
                        if holder_warnings is not None and len(holders) >= 2:
                            holder_text = ", ".join(mask_pan(p) for p in holders)
                            owner_text = mask_pan(owner_pan)
                            holder_warnings.append(
                                f"Account {label} is a joint account of PAN {holder_text}. "
                                f"This file names PAN {mask_pan(person_pan)}, who is not a holder; "
                                f"its rows are filed in the joint account under PAN {owner_text}."
                            )
                        return acc, row
                else:
                    return acc, row
            if _is_real_account_number(conn, acc, row):
                if not manual and _account_named_by_earlier_import(
                    conn, int(row["id"]), person_pan
                ):
                    return acc, row
                message = _owner_refusal_message(
                    row, person_pan, manual=manual, user_chosen=user_chosen
                )
                if (preview and chosen is None) or allow_conflict:
                    if preview and account_warnings is not None:
                        account_warnings.append(
                            message
                            + f" Choose PAN {mask_pan(owner_pan)} to file this file under the present owner."
                        )
                    return acc, row
                raise OwnerConflictError(message, account_key=acc.account_key)
            if manual and row["kind"] == "mf_folio":
                parts = folio_parts(row["external_id"])
                own_folios = [
                    cand
                    for cand in _active_rows(conn, "mf_folio", planned_accounts)
                    if str(cand["owner_pan"] or "").strip().upper() == person_pan
                    and folio_parts(str(cand["external_id"] or "")) == parts
                ]
                if own_folios:
                    house_matches = [
                        cand
                        for cand in own_folios
                        if not _fund_prefixes(file_isins)
                        or not _account_fund_prefixes(conn, cand)
                        or bool(_account_fund_prefixes(conn, cand) & _fund_prefixes(file_isins))
                    ]
                    if house_matches:
                        return acc, house_matches[0]
                    return (
                        _own_folio_for_pan(conn, acc, person_pan, planned_accounts),
                        None,
                    )
                label = account_label(
                    row["institution"], row["external_id"], row["kind"]
                )
                if not confirm_shared_folio:
                    raise SharedFolioConfirmationRequired(
                        f"Folio {label} is already there for PAN {mask_pan(owner_pan)}. "
                        "A joint folio is entered once. If this is the same joint folio, the "
                        "units may already be there. Add this entry to it? Confirm to save under "
                        "that folio."
                    )
                if row["holding_pattern"] != "joint":
                    conn.execute(
                        "UPDATE accounts SET holding_pattern = 'joint' WHERE id = ?",
                        (int(row["id"]),),
                    )
                return acc, row
            if acc.kind == "mf_folio":
                if _is_placeholder_account_name(acc.external_id):
                    return _own_account_for_pan(conn, acc, person_pan, planned_accounts)
                return _own_folio_for_pan(conn, acc, person_pan, planned_accounts), None
            return _own_account_for_pan(conn, acc, person_pan, planned_accounts)

    if (
        row is None
        and acc.kind == "mf_folio"
        and _find_exact_account(conn, acc, planned_accounts) is not None
    ):
        # The search above passed over another person's folio: same number, other fund house.
        if _is_placeholder_account_name(acc.external_id):
            return _own_account_for_pan(conn, acc, person_pan or "", planned_accounts)
        return _own_folio_for_pan(conn, acc, person_pan or "", planned_accounts), None

    return acc, row


@dataclass(slots=True)
class AccountMatching:
    assumed_pan: str | None
    unconfirmed: list[UnconfirmedAccount]
    existing_acc_ids: dict[str, int]
    account_identities: dict[str, tuple[str, str, str]]
    effective_pan_by_key: dict[str, str | None]
    account_pans: dict[str, str | None]
    secondary_joint_keys: set[str]
    account_warnings: list[str] = field(default_factory=list)
    holder_warnings: list[str] = field(default_factory=list)


def _statement_account_isins(parsed: ParsedStatement) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for ev in parsed.events:
        inst = parsed.instruments.get(ev.instrument_key)
        if inst is not None and inst.isin:
            out.setdefault(ev.account_key, set()).add(inst.isin)
    for snap in parsed.snapshots:
        inst = parsed.instruments.get(snap.instrument_key)
        if inst is not None and inst.isin:
            out.setdefault(snap.account_key, set()).add(inst.isin)
    return out


def _statement_account_kinds(parsed: ParsedStatement) -> dict[str, str]:
    """The kind of asset a statement's account rows belong to (a fund entry where it is a fund)."""
    kinds: dict[str, set[str]] = {}
    for ev in parsed.events:
        inst = parsed.instruments.get(ev.instrument_key)
        if inst is not None:
            kinds.setdefault(ev.account_key, set()).add(inst.kind)
    for snap in parsed.snapshots:
        inst = parsed.instruments.get(snap.instrument_key)
        if inst is not None:
            kinds.setdefault(snap.account_key, set()).add(inst.kind)
    return {
        key: "mutual_fund" if "mutual_fund" in values else sorted(values)[0]
        for key, values in kinds.items()
        if values
    }


def _joint_account_has_primary_statement(conn: sqlite3.Connection, account_id: int) -> bool:
    """Whether a real statement that supplied (not copied) this account is still imported."""
    marks = ",".join("?" * len(REAL_STATEMENT_SOURCES))
    rows = conn.execute(
        f"""
        SELECT c.content FROM import_commits c
        JOIN import_files f ON f.id = c.import_file_id
        WHERE f.status = 'committed' AND f.source_kind IN ({marks})
        """,
        tuple(REAL_STATEMENT_SOURCES),
    ).fetchall()
    for r in rows:
        try:
            content = json.loads(r["content"])
        except (TypeError, ValueError):
            continue
        if not isinstance(content, dict):
            continue
        account_ids = content.get("account_ids") or {}
        joint_copies = {str(k) for k in (content.get("joint_copies") or ())}
        for key, target in account_ids.items():
            try:
                if int(target) == int(account_id) and str(key) not in joint_copies:
                    return True
            except (TypeError, ValueError):
                continue
    return False


def match_accounts(
    conn: sqlite3.Connection,
    parsed: ParsedStatement,
    confirmations: dict[str, str],
    account_overrides: Mapping[str, int] | None = None,
    account_pins: Mapping[str, int] | None = None,
    *,
    joint_primary_account_ids: Collection[int] | None = None,
) -> AccountMatching:
    """Match a parsed statement's accounts to existing accounts and confirmed PANs."""
    overrides = clean_account_overrides(conn, account_overrides)
    pins = clean_account_overrides(conn, account_pins)
    validate_linked_account_pans(conn, list(parsed.accounts), overrides, confirmations)
    known_pans = [r["pan"] for r in conn.execute("SELECT pan FROM pans")]
    assumed_pan = known_pans[0] if len(known_pans) == 1 else None
    unconfirmed: list[UnconfirmedAccount] = []
    existing_acc_ids: dict[str, int] = {}
    account_identities: dict[str, tuple[str, str, str]] = {}
    effective_pan_by_key: dict[str, str | None] = {}
    account_pans: dict[str, str | None] = {}
    secondary_joint_keys: set[str] = set()
    account_warnings: list[str] = []
    holder_warnings: list[str] = []
    account_isins = _statement_account_isins(parsed)
    account_kinds = _statement_account_kinds(parsed)
    planned_accounts: list[dict[str, object]] = []
    next_planned_id = -1

    def _planned_row(
        acc: ParsedAccount, institution: str, external_id: str, owner: str | None
    ) -> dict[str, object]:
        nonlocal next_planned_id
        row = {
            "id": next_planned_id,
            "kind": acc.kind,
            "institution": institution,
            "external_id": external_id,
            "owner_pan": owner,
            "status": "active",
            "holding_pattern": acc.holding_pattern,
            "fund_prefixes": _fund_prefixes(account_isins.get(acc.account_key, ())),
        }
        next_planned_id -= 1
        return row

    for acc in parsed.accounts:
        key = acc.account_key
        confirmed = confirmations.get(key)
        override_id = overrides.get(key)
        pin_id = pins.get(key)
        if override_id is not None:
            row = conn.execute("SELECT * FROM accounts WHERE id = ?", (override_id,)).fetchone()
            existing_pan = row["owner_pan"]
            existing_acc_ids[key] = override_id
            account_identities[key] = (
                row["kind"], row["institution"], row["external_id"],
            )
            target_inst, target_ext = row["institution"], row["external_id"]
            is_secondary = False
            linked_no_pan = existing_pan is None
            needs_conf = linked_no_pan
            effective_pan = existing_pan or confirmed or acc.detected_pan
            account_pans[key] = effective_pan
            effective_pan_by_key[key] = effective_pan
            unconfirmed.append(
                UnconfirmedAccount(
                    account_key=key,
                    institution=target_inst,
                    external_id=target_ext,
                    kind=row["kind"],
                    detected_pan=acc.detected_pan,
                    existing_pan=existing_pan,
                    holding_pattern=acc.holding_pattern,
                    needs_confirmation=needs_conf,
                    is_secondary_joint_copy=is_secondary,
                    confirmed_pan=confirmed or existing_pan,
                    linked_account_without_pan=linked_no_pan,
                )
            )
            continue
        if pin_id is not None:
            row = conn.execute("SELECT * FROM accounts WHERE id = ?", (pin_id,)).fetchone()
            if row is not None and row["status"] == "active":
                existing_pan = row["owner_pan"]
                existing_acc_ids[key] = pin_id
                account_identities[key] = (
                    row["kind"], row["institution"], row["external_id"],
                )
                target_inst, target_ext = row["institution"], row["external_id"]
                effective_pan = existing_pan or confirmed or acc.detected_pan
                needs_conf = existing_pan is None
                if acc.external_id == "ZERODHA-PRIMARY" and acc.detected_pan is None and existing_pan is None:
                    needs_conf = True
                account_pans[key] = effective_pan
                effective_pan_by_key[key] = effective_pan
                unconfirmed.append(
                    UnconfirmedAccount(
                        account_key=key,
                        institution=target_inst,
                        external_id=target_ext,
                        kind=row["kind"],
                        detected_pan=acc.detected_pan,
                        existing_pan=existing_pan,
                        holding_pattern=acc.holding_pattern,
                        needs_confirmation=needs_conf,
                        is_secondary_joint_copy=False,
                        confirmed_pan=existing_pan or confirmed or acc.detected_pan,
                    )
                )
                continue

        warned_before = len(account_warnings)
        resolved_acc, row = resolve_account(
            conn,
            acc,
            confirmed,
            source_kind=parsed.source_kind,
            preview=True,
            file_isins=account_isins.get(key, ()),
            planned_accounts=planned_accounts,
            account_warnings=account_warnings,
            holder_warnings=holder_warnings,
            inst_kind=account_kinds.get(key),
        )
        real_row = row if row is not None and int(row["id"]) > 0 else None
        existing_pan = real_row["owner_pan"] if real_row else None
        target_inst = row["institution"] if row is not None else resolved_acc.institution
        target_ext = row["external_id"] if row is not None else resolved_acc.external_id
        target_kind = row["kind"] if row is not None else resolved_acc.kind
        if real_row is not None:
            existing_acc_ids[key] = int(real_row["id"])
        account_identities[key] = (target_kind, target_inst, target_ext)

        is_secondary = False
        if (
            acc.holding_pattern == "joint"
            and existing_pan
            and acc.detected_pan
            and existing_pan != acc.detected_pan
            and real_row is not None
            and (
                int(real_row["id"]) in joint_primary_account_ids
                if joint_primary_account_ids is not None
                else _joint_account_has_primary_statement(conn, int(real_row["id"]))
            )
        ):
            # A second holder's copy adds nothing only while the statement it copies is still
            # imported. Once no such first statement is left, it is replayed as an ordinary one.
            is_secondary = True
            secondary_joint_keys.add(key)

        needs_conf = existing_pan is None or (
            acc.detected_pan is not None
            and existing_pan != acc.detected_pan
            and not is_secondary
        )
        if acc.external_id == "ZERODHA-PRIMARY" and real_row is not None and acc.detected_pan is None:
            needs_conf = True

        effective_pan = (
            existing_pan
            or confirmed
            or resolved_acc.detected_pan
        )
        effective_pan_by_key[key] = effective_pan
        account_pans[key] = effective_pan
        if row is None:
            planned_accounts.append(
                _planned_row(resolved_acc, target_inst, target_ext, effective_pan)
            )
        if parsed.source_kind == "zerodha_tradebook":
            # A client id in the file names the broker account; the generic fallback does not.
            generic_account = _is_placeholder_account_name(acc.external_id)
        else:
            compact_ext = (
                normalize_demat_id(acc.external_id)
                if acc.kind in ("demat", "broker")
                else ""
            )
            real_number = bool(compact_ext and DEPOSITORY_NUMBER_RE.match(compact_ext))
            generic_account = _is_placeholder_account_name(acc.external_id) or not real_number
        owner_choice = bool(
            len(known_pans) > 1
            and confirmed is None
            and real_row is not None
            and existing_pan is not None
            and acc.detected_pan is None
            and not acc.holder_pans
            and not is_secondary
            and generic_account
        )
        unconfirmed.append(
            UnconfirmedAccount(
                account_key=key,
                institution=target_inst,
                external_id=target_ext,
                kind=target_kind,
                detected_pan=acc.detected_pan,
                existing_pan=existing_pan,
                holding_pattern=acc.holding_pattern,
                needs_confirmation=needs_conf,
                is_secondary_joint_copy=is_secondary,
                confirmed_pan=confirmed,
                owner_conflict=" ".join(account_warnings[warned_before:]) or None,
                owner_choice_required=owner_choice,
            )
        )

    return AccountMatching(
        assumed_pan=assumed_pan,
        unconfirmed=unconfirmed,
        existing_acc_ids=existing_acc_ids,
        account_identities=account_identities,
        effective_pan_by_key=effective_pan_by_key,
        account_pans=account_pans,
        secondary_joint_keys=secondary_joint_keys,
        account_warnings=account_warnings,
        holder_warnings=holder_warnings,
    )
