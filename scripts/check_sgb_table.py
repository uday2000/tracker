#!/usr/bin/env python3
"""Check the shipped SGB tranche CSV against local copies of its sources (issue #22).

Usage:
  uv run python scripts/check_sgb_table.py [--sources DIR] [--csv FILE]

`--sources` is the scratch folder of local RBI/NSE/BSE/BSE-mirror source files (read only); when it
is omitted only the structural checks run. `pdftotext` is needed for the NSE listing circular PDFs.
"""

from __future__ import annotations

import argparse
import csv
import html
import re
import subprocess
import sys
from collections import Counter
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CSV = ROOT / "src" / "chavanni" / "data" / "sgb_tranches.csv"
FIELDS = (
    "isin",
    "nse_symbol",
    "series_name",
    "issue_date",
    "maturity_date",
    "issue_price_per_gram",
    "coupon_pct",
    "source_issue",
    "source_isin",
)


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        missing = [f for f in FIELDS if f not in (reader.fieldnames or [])]
        if missing:
            raise SystemExit(f"{path}: missing columns {missing}")
        return [dict(row) for row in reader]


def _isin_ok(isin: str) -> bool:
    if not re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}[0-9]", isin):
        return False
    digits = "".join(ch if ch.isdigit() else str(ord(ch) - 55) for ch in isin)
    total = 0
    for i, ch in enumerate(reversed(digits)):
        value = int(ch)
        if i % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _date(text: str, fmt: str) -> date:
    return date.fromisoformat(text) if fmt == "iso" else datetime.strptime(text, fmt).date()


def _pdf_text(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith(b"%PDF"):
        res = subprocess.run(
            ["pdftotext", "-layout", str(path), "-"],
            capture_output=True,
            text=True,
            check=False,
        )
        return res.stdout
    text = raw.decode("utf-8", errors="replace")
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", text, flags=re.S | re.I)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return re.sub(r"\s+", " ", text)


def _field_tokens(text: str, label: str) -> list[str]:
    out: list[str] = []
    for match in re.finditer(rf"{label}\s*[:|]?\s*([^\n]+)", text, re.I):
        line = match.group(1).strip()
        out.extend(line.split())
    return out


def _normal_date_token(token: str) -> str | None:
    token = token.strip("| ")
    for fmt in ("%d-%b-%Y", "%d-%b-%y", "%d-%B-%Y", "%d-%B-%y"):
        try:
            return datetime.strptime(token, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _check_structure(rows: list[dict[str, str]]) -> list[str]:
    errors: list[str] = []
    if len(rows) != 67:
        errors.append(f"expected 67 rows, found {len(rows)}")
    if len({r["isin"] for r in rows}) != len(rows):
        errors.append("duplicate ISIN")
    if len({r["nse_symbol"] for r in rows}) != len(rows):
        errors.append("duplicate NSE symbol")
    previous_issue: date | None = None
    for index, row in enumerate(rows, 1):
        for field in FIELDS:
            if not (row.get(field) or "").strip():
                errors.append(f"row {index} ({row['isin']}): empty {field}")
        if not _isin_ok(row["isin"]):
            errors.append(f"row {index} ({row['isin']}): invalid ISIN check digit")
        issue = date.fromisoformat(row["issue_date"])
        maturity = date.fromisoformat(row["maturity_date"])
        expected_maturity = issue.replace(year=issue.year + 8)
        if maturity != expected_maturity:
            errors.append(
                f"row {index} ({row['isin']}): maturity {maturity} is not issue + 8 years"
            )
        if previous_issue is not None and issue <= previous_issue:
            errors.append(f"row {index} ({row['isin']}): issue dates not increasing")
        previous_issue = issue
    return errors


def _check_cdsl_annex(rows: list[dict[str, str]], sources: Path) -> tuple[set[int], list[str]]:
    annex = sources / "cdsl_annex.txt"
    if not annex.exists():
        pdf = sources / "cdsl_annex.pdf"
        if not pdf.exists():
            return set(), []
        text = _pdf_text(pdf)
    else:
        text = annex.read_text(encoding="utf-8", errors="replace")
    # The Annex I table prints one tranche per serial number with price, issue date and redemption.
    pattern = re.compile(
        r"^[ \t\f]*(\d{1,2})[ \t]+.*?[ \t](\d{4})[ \t]+(\d{2}-[A-Za-z]{3}-\d{2})[ \t]+"
        r"(\d{2}-[A-Za-z]{3}-\d{2})[ \t]+(\d{2}-[A-Za-z]{3}-\d{2})[ \t]*$",
        re.M,
    )
    checked: set[int] = set()
    errors: list[str] = []
    for match in pattern.finditer(text):
        serial = int(match.group(1))
        if not 1 <= serial <= 37 or serial > len(rows):
            continue
        row = rows[serial - 1]
        price, issue_s, _premature_s, redemption_s = match.groups()[1:]
        issue = _normal_date_token(issue_s)
        maturity = _normal_date_token(redemption_s)
        if str(price) != row["issue_price_per_gram"]:
            errors.append(
                f"CDSL annex row {serial} ({row['isin']}): price {price} != {row['issue_price_per_gram']}"
            )
        if issue != row["issue_date"]:
            errors.append(
                f"CDSL annex row {serial} ({row['isin']}): issue {issue} != {row['issue_date']}"
            )
        if maturity != row["maturity_date"]:
            errors.append(
                f"CDSL annex row {serial} ({row['isin']}): maturity {maturity} != {row['maturity_date']}"
            )
        if not (str(price) == row["issue_price_per_gram"] and issue == row["issue_date"] and maturity == row["maturity_date"]):
            continue
        checked.add(serial - 1)
    if len(checked) != 37:
        errors.append(f"CDSL annex: parsed {len(checked)} of 37 early tranches")
    return checked, errors


def _cml_sources(sources: Path) -> dict[str, Path]:
    """ISIN -> local NSE listing circular (PDF, or the NoticeBlue HTML mirror for CML35007)."""
    out: dict[str, Path] = {}
    candidates: list[Path] = []
    for folder in (sources, sources / "cml_pdfs"):
        if folder.is_dir():
            candidates.extend(sorted(folder.glob("CML*.pdf")))
            candidates.extend(sorted(folder.glob("nb_cml*.html")))
    for path in candidates:
        if path.name.lower().startswith("test_") or "CML36336" in path.name:
            continue
        try:
            text = _pdf_text(path)
        except OSError:
            continue
        for isin in set(re.findall(r"IN0020\d{6}", text)):
            if isin not in out:
                out[isin] = path
    return out


def _check_cmls(
    rows: list[dict[str, str]], sources: Path
) -> tuple[Counter[str], set[int], list[str], list[int]]:
    by_isin = {r["isin"]: (i, r) for i, r in enumerate(rows)}
    found = _cml_sources(sources)
    checked: Counter[str] = Counter()
    rows_checked: set[int] = set()
    errors: list[str] = []
    unchecked_coupon: list[int] = []
    corrigendum = sources / "cml_pdfs" / "CML36336.pdf"
    corrigendum_text = _pdf_text(corrigendum) if corrigendum.exists() else ""
    for isin, path in found.items():
        if isin not in by_isin:
            continue
        index, row = by_isin[isin]
        text = _pdf_text(path)
        if isin not in text:
            continue
        rows_checked.add(index)
        # Issue date: some early NSE circulars omit it (the CDSL annex checks those).
        issue_tokens = _field_tokens(text, r"Issue Date")
        if not issue_tokens:
            issue_tokens = _field_tokens(text, r"Date of Allotment")
        issue_dates = {d for t in issue_tokens if (d := _normal_date_token(t))}
        if issue_dates:
            if row["issue_date"] not in issue_dates:
                errors.append(f"CML {path.name} ({isin}): issue dates {sorted(issue_dates)}")
            else:
                checked["issue_date"] += 1
        # Redemption/maturity: rows 25 and 28 have a documented one-day typo in the NSE PDF; the
        # CDSL annex (above) carries the corrected 8-year date.
        redemption_tokens = _field_tokens(text, r"Redemption Date")
        redemption_dates = {d for t in redemption_tokens if (d := _normal_date_token(t))}
        if index not in (24, 27) and redemption_dates:
            if row["maturity_date"] not in redemption_dates:
                errors.append(
                    f"CML {path.name} ({isin}): redemption dates {sorted(redemption_dates)}"
                )
            else:
                checked["maturity_date"] += 1
        # Face value / nominal issue price.
        face_tokens = _field_tokens(text, r"Face Value")
        faces = {t.strip("|,. ") for t in face_tokens}
        if row["issue_price_per_gram"] in faces:
            checked["issue_price_per_gram"] += 1
        elif re.search(rf"Face\s+Value[^\n]*\b{re.escape(row['issue_price_per_gram'])}\b", text, re.I):
            checked["issue_price_per_gram"] += 1
        else:
            errors.append(
                f"CML {path.name} ({isin}): face value {row['issue_price_per_gram']} not in {sorted(faces)[:5]}"
            )
        # Coupon: series III of 2017-18 printed 2.75% and was corrected by CML36336.
        if isin == "IN0020170059" and corrigendum_text:
            norm = re.sub(r"\s+", " ", corrigendum_text).lower()
            if re.search(r"coupon rate\s+as\s+2\.50%", norm):
                checked["coupon_pct"] += 1
            else:
                errors.append("CML36336 corrigendum: corrected coupon 2.50% not found")
        else:
            coupon_tokens = _field_tokens(text, r"Coupon Rate")
            coupons = {t.rstrip("|%") for t in coupon_tokens if "%" in t}
            expected = row["coupon_pct"]
            matched_coupon = any(
                Decimal(c) == Decimal(expected) for c in coupons if re.fullmatch(r"[0-9.]+", c)
            )
            if matched_coupon:
                checked["coupon_pct"] += 1
            else:
                errors.append(
                    f"CML {path.name} ({isin}): coupon {expected}% not in {sorted(coupons)}"
                )
    # The two 2016-17 Series III/IV tranches have no local NSE circular.
    for index in (5, 6):
        if index not in rows_checked:
            unchecked_coupon.append(index)
    return checked, rows_checked, errors, unchecked_coupon


def _check_early_coupons(rows: list[dict[str, str]], sources: Path) -> tuple[set[int], list[str]]:
    path = sources / "hit_CMTR33442.txt"
    if not path.exists():
        return set(), []
    text = path.read_text(encoding="utf-8", errors="replace")
    checked: set[int] = set()
    errors: list[str] = []
    for index, row in enumerate(rows[:5]):
        match = re.search(
            rf"{re.escape(row['nse_symbol'])}\s+GB\s+([0-9.]+)%", text
        )
        if match is None:
            errors.append(f"CMTR33442: {row['nse_symbol']} coupon not found")
            continue
        if match.group(1) != row["coupon_pct"]:
            errors.append(
                f"CMTR33442: {row['nse_symbol']} coupon {match.group(1)}% != {row['coupon_pct']}%"
            )
        else:
            checked.add(index)
    return checked, errors


def _check_appsec(rows: list[dict[str, str]], sources: Path) -> tuple[int, list[str]]:
    pairs: dict[str, set[str]] = {}
    for path in sorted(sources.glob("appsec_*.csv")) + sorted(sources.glob("APPSEC_*.CSV")):
        for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            parts = [p.strip() for p in line.split(",")]
            for i, part in enumerate(parts):
                if re.fullmatch(r"IN0020\d{6}", part):
                    symbol = parts[i - 1] if i > 0 else ""
                    pairs.setdefault(part, set()).add(symbol)
                    break
    errors: list[str] = []
    matched = 0
    for row in rows:
        symbols = pairs.get(row["isin"])
        if symbols is None or row["nse_symbol"] not in symbols:
            errors.append(
                f"APPSEC files: {row['isin']} / {row['nse_symbol']} not matched ({symbols})"
            )
        else:
            matched += 1
    return matched, errors


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--csv", type=Path, default=DEFAULT_CSV)
    parser.add_argument("--sources", type=Path, default=None)
    args = parser.parse_args()
    rows = _read_csv(args.csv)
    errors = _check_structure(rows)
    print(f"Packaged table: {args.csv} ({len(rows)} rows)")
    if args.sources is not None:
        sources: Path = args.sources
        annex_checked, annex_errors = _check_cdsl_annex(rows, sources)
        errors.extend(annex_errors)
        if annex_checked:
            print(
                f"CDSL Annex I: {len(annex_checked)} rows checked for issue date, price and maturity"
            )
        cml_checked, cml_rows, cml_errors, unchecked_coupon = _check_cmls(rows, sources)
        errors.extend(cml_errors)
        print(f"NSE listing circulars/mirror: {len(cml_rows)} rows, {dict(cml_checked)}")
        early_coupon, early_errors = _check_early_coupons(rows, sources)
        errors.extend(early_errors)
        print(f"CMTR33442 early coupon security names: {len(early_coupon)} rows checked")
        appsec_count, appsec_errors = _check_appsec(rows, sources)
        errors.extend(appsec_errors)
        print(f"NSE APPSEC files: {appsec_count} ISIN/symbol pairs checked")
        # Field coverage summary.
        issue_checked = len(annex_checked | cml_rows)
        maturity_checked = len(annex_checked | {
            i for i in cml_rows if i not in (24, 27) or i in annex_checked
        })
        price_checked = len(annex_checked | cml_rows)
        coupon_checked = len(early_coupon | {
            i for i in cml_rows if i not in (5, 6) or i in early_coupon
        })
        print(
            f"Coverage: issue_date {issue_checked}/{len(rows)}, maturity {maturity_checked}/{len(rows)}, "
            f"price {price_checked}/{len(rows)}, coupon {coupon_checked}/{len(rows)}"
        )
        if unchecked_coupon:
            print("Coupon not checkable from local S/sgb files:")
            for index in unchecked_coupon:
                row = rows[index]
                print(f"  row {index + 1}: {row['isin']} ({row['series_name']}, {row['nse_symbol']})")
    if errors:
        print(f"FAILED: {len(errors)} mismatch(es)")
        for error in errors:
            print(f"  - {error}")
        return 1
    print("OK: packaged SGB table matches the local sources checked")
    return 0


if __name__ == "__main__":
    sys.exit(main())
