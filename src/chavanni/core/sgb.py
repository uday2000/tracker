"""Offline Sovereign Gold Bond tranche table and clean-price helpers (issue #22).

The tranche details live in `chavanni/data/sgb_tranches.csv`, alongside the other built-in reference datasets, keyed by ISIN. They are
worked out from the ISIN whenever needed and are not copied into the database. An instrument's own
`metadata` is read only where the table has nothing (an unknown ISIN whose details the user
entered), so the built-in table wins wherever it has a value.

The NSE capital-market circular CMTR/32540 (9 June 2016) says trading in Sovereign Gold Bonds is
"inclusive of accrued interest i.e. dirty price". NSE Bhavcopy closes are therefore dirty and the
accrued coupon since the last half-yearly coupon date is taken out of the close.
"""

from __future__ import annotations

import calendar
import csv
import io
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from importlib.resources import files

ZERO = Decimal("0")
# Exchange-published prices for SGBs are dirty (they include accrued coupon); a user-typed price
# (source "manual") or a trade price is not cleaned.
EXCHANGE_PRICE_SOURCES = frozenset({"nse_bhavcopy", "yahoo_historical", "yahoo_nse"})
# Only series 2015-I is the Sovereign Gold Bond Scheme, 2015 (the later FY 2015-16 tranches were
# notified under separate titles; issue #23 fix round).
SGB_2015_SCHEME_SERIES = frozenset({"2015-I"})


@dataclass(frozen=True, slots=True)
class SgbTranche:
    """One row of the built-in RBI/NSE/BSE tranche table."""

    isin: str
    nse_symbol: str
    series_name: str
    issue_date: date
    maturity_date: date
    issue_price_per_gram: Decimal
    coupon_pct: Decimal
    source_issue: str
    source_isin: str


@dataclass(frozen=True, slots=True)
class SgbDetails:
    """Effective details of one SGB: the built-in row where present, else user metadata."""

    isin: str | None
    issue_date: date | None
    maturity_date: date | None
    face_value: Decimal | None
    coupon_pct: Decimal | None
    nse_symbol: str | None = None
    series_name: str | None = None
    source_issue: str | None = None
    source_isin: str | None = None
    from_builtin_table: bool = False
    has_user_details: bool = False

    @property
    def complete(self) -> bool:
        return all(
            value is not None
            for value in (self.issue_date, self.maturity_date, self.face_value, self.coupon_pct)
        )

    @property
    def price_basis_known(self) -> bool:
        """Whether accrued coupon can be worked out (issue date, face value and coupon known)."""
        return all(
            value is not None
            for value in (self.issue_date, self.face_value, self.coupon_pct)
        )

    @property
    def is_2015_scheme(self) -> bool | None:
        """True for the 2015 Scheme tranches, False for a known later series, None if unknown."""
        if not self.series_name:
            return None
        return self.series_name in SGB_2015_SCHEME_SERIES


def _parse_date(value: object) -> date | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _parse_decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = Decimal(text)
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() and parsed >= ZERO else None


@lru_cache(maxsize=1)
def load_sgb_table() -> dict[str, SgbTranche]:
    """Load the shipped tranche table keyed by ISIN."""

    text = files("chavanni").joinpath("data", "sgb_tranches.csv").read_text(encoding="utf-8-sig")
    out: dict[str, SgbTranche] = {}
    for row in csv.DictReader(io.StringIO(text)):
        isin = (row.get("isin") or "").strip().upper()
        if not isin:
            continue
        issue = _parse_date(row.get("issue_date"))
        maturity = _parse_date(row.get("maturity_date"))
        price = _parse_decimal(row.get("issue_price_per_gram"))
        coupon = _parse_decimal(row.get("coupon_pct"))
        if issue is None or maturity is None or price is None or coupon is None:
            raise ValueError(f"Invalid SGB tranche row for ISIN {isin}")
        out[isin] = SgbTranche(
            isin=isin,
            nse_symbol=(row.get("nse_symbol") or "").strip(),
            series_name=(row.get("series_name") or "").strip(),
            issue_date=issue,
            maturity_date=maturity,
            issue_price_per_gram=price,
            coupon_pct=coupon,
            source_issue=(row.get("source_issue") or "").strip(),
            source_isin=(row.get("source_isin") or "").strip(),
        )
    return out


def tranche_for_isin(isin: str | None) -> SgbTranche | None:
    clean = (isin or "").strip().upper()
    if not clean:
        return None
    return load_sgb_table().get(clean)


def _metadata_sgb_values(metadata: Mapping[str, object] | None) -> dict[str, object]:
    """Read user-entered SGB details from instrument metadata (unknown ISINs only)."""

    meta = metadata if isinstance(metadata, Mapping) else {}
    issue = meta.get("issue_date")
    maturity = meta.get("maturity_date")
    face = meta.get("face_value")
    if face is None:
        face = meta.get("issue_price_per_gram")
    coupon = meta.get("coupon_pct")
    if coupon is None:
        coupon = meta.get("coupon")
    has_user_details = any(
        value not in (None, "") for value in (issue, maturity, face, coupon)
    )
    return {
        "issue_date": _parse_date(issue),
        "maturity_date": _parse_date(maturity),
        "face_value": _parse_decimal(face),
        "coupon_pct": _parse_decimal(coupon),
        "has_user_details": has_user_details,
    }


def effective_sgb_details(
    isin: str | None,
    metadata: Mapping[str, object] | None = None,
) -> SgbDetails:
    """Effective tranche details for an SGB: table first, user metadata only where it is absent."""

    clean_isin = (isin or "").strip().upper() or None
    row = tranche_for_isin(clean_isin)
    user = _metadata_sgb_values(metadata)
    if row is not None:
        # Every field the built-in table has wins; user metadata only fills a field it lacks.
        return SgbDetails(
            isin=clean_isin,
            issue_date=row.issue_date,
            maturity_date=row.maturity_date,
            face_value=row.issue_price_per_gram,
            coupon_pct=row.coupon_pct,
            nse_symbol=row.nse_symbol or None,
            series_name=row.series_name or None,
            source_issue=row.source_issue or None,
            source_isin=row.source_isin or None,
            from_builtin_table=True,
        )
    return SgbDetails(
        isin=clean_isin,
        issue_date=user["issue_date"],
        maturity_date=user["maturity_date"],
        face_value=user["face_value"],
        coupon_pct=user["coupon_pct"],
        has_user_details=bool(user["has_user_details"]),
    )


def add_months(value: date, months: int) -> date:
    """Calendar month addition clamping the day to the target month's last day."""

    total = value.year * 12 + (value.month - 1) + months
    year, month_index = divmod(total, 12)
    month = month_index + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(value.day, last_day))


def sgb_accrued_interest(details: SgbDetails, on_date: date) -> Decimal:
    """Accrued half-yearly coupon in the dirty price on `on_date`, rounded to paise.

    Zero when the details are incomplete (use `price_basis_known` to tell an unknown basis from
    a known zero), on/before the issue date, on a coupon date, or after maturity. Day count is
    actual days since the last half-yearly coupon date over 365, the convention the existing SGB
    clean-price calculation used.
    """

    issue = details.issue_date
    face = details.face_value
    coupon = details.coupon_pct
    if issue is None or face is None or coupon is None or face <= ZERO or coupon < ZERO:
        return ZERO
    if on_date <= issue:
        return ZERO
    if details.maturity_date is not None and on_date > details.maturity_date:
        return ZERO
    months = (on_date.year - issue.year) * 12 + (on_date.month - issue.month)
    half_years = max(0, months // 6)
    last_coupon = add_months(issue, half_years * 6)
    while last_coupon > on_date and half_years > 0:
        half_years -= 1
        last_coupon = add_months(issue, half_years * 6)
    while add_months(issue, (half_years + 1) * 6) <= on_date:
        half_years += 1
        last_coupon = add_months(issue, half_years * 6)
    days = (on_date - last_coupon).days
    if days <= 0:
        return ZERO
    return (face * coupon / Decimal("100") * Decimal(days) / Decimal("365")).quantize(
        Decimal("0.01")
    )


def sgb_clean_price(details: SgbDetails, close_price: Decimal, on_date: date) -> tuple[Decimal, bool]:
    """Published price less accrued coupon, and whether the clean basis is known.

    When the issue date, face value or coupon is missing, the accrued coupon is unknown: the price
    stays as published and the caller labels it estimated.
    """

    if not details.price_basis_known:
        return close_price, False
    accrued = sgb_accrued_interest(details, on_date)
    if accrued > ZERO and close_price > accrued:
        return close_price - accrued, True
    return close_price, True


def previous_weekday(on_date: date) -> date:
    """The weekday before `on_date` (Monday goes back to Friday)."""

    day = on_date - timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def clean_sgb_exchange_prices(
    isin: str | None,
    metadata: Mapping[str, object] | None,
    points: list[tuple[date, str, Decimal, Decimal | None]],
) -> tuple[list[tuple[Decimal, Decimal | None]], bool]:
    """Clean every exchange price row of one SGB in one place, when prices are loaded for use.

    `points` are `(as_of, source, price, prev_close)` sorted by date. Rows from non-exchange
    sources (a user-typed price) are returned unchanged. For an exchange row the close is cleaned
    with accrued coupon up to its own date and `prev_close` with accrued coupon up to the previous
    trading day: the newest earlier exchange price held for the bond within 7 days, else the
    previous weekday. Returns cleaned `(price, prev_close)` pairs and whether any exchange row has
    an unknown clean basis (coupon/details missing).
    """

    details = effective_sgb_details(isin, metadata)
    known = details.price_basis_known
    exchange_dates = sorted(
        {d for d, source, _price, _prev in points if source in EXCHANGE_PRICE_SOURCES}
    )
    out: list[tuple[Decimal, Decimal | None]] = []
    estimated = False
    for on_date, source, price, prev_close in points:
        if source not in EXCHANGE_PRICE_SOURCES:
            out.append((price, prev_close))
            continue
        if not known:
            estimated = True
            out.append((price, prev_close))
            continue
        clean_close, _ = sgb_clean_price(details, price, on_date)
        clean_prev = prev_close
        if prev_close is not None:
            earlier = [d for d in exchange_dates if d < on_date and (on_date - d).days <= 7]
            prev_date = max(earlier) if earlier else previous_weekday(on_date)
            clean_prev, _ = sgb_clean_price(details, prev_close, prev_date)
        out.append((clean_close, clean_prev))
    return out, estimated
