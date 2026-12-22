"""NSE UDiFF Capital Market Bhavcopy bulk EOD price sync (no API key)."""

from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
import zipfile
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation

import httpx

from chavanni.core.clock import today_ist
from chavanni.core.db.connect import write_tx
from chavanni.core.ledger.isin_history import instrument_group_ids, isin_map
from chavanni.core.ledger.models import is_etf_instrument
from chavanni.core.ledger.scope import instruments_that_matter

NSE_BHAVCOPY_URL = (
    "https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{ymd}_F_0000.csv.zip"
)
BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/zip,application/octet-stream,*/*;q=0.8",
    "Referer": "https://www.nseindia.com/",
}
MAX_ZIP_UNCOMPRESSED = 150 * 1024 * 1024  # 150 MB cap
DEFAULT_GAP_FILL_DAYS = 14
# app_settings row holding market days with no Bhavcopy (holidays), so they are not fetched again.
NO_DATA_DAYS_KEY = "feed_state_nse_bhavcopy_no_data_days"
# app_settings row holding how many times a given day returned a valid but empty Bhavcopy.
EMPTY_RETRIES_KEY = "feed_state_nse_bhavcopy_empty_retries"
# A valid file with no rows is retried this many sync runs before the day is recorded as no-data.
EMPTY_BHAVCOPY_MAX_ATTEMPTS = 3


@dataclass(frozen=True, slots=True)
class BhavcopyRow:
    trade_date: date
    symbol: str
    series: str
    isin: str
    close_price: Decimal
    prev_close: Decimal | None


def parse_bhavcopy_csv(
    text: str, *, stats: dict[str, int] | None = None
) -> list[BhavcopyRow]:
    """Parse NSE UDiFF CM Bhavcopy CSV text."""
    reader = csv.DictReader(io.StringIO(text))
    out: list[BhavcopyRow] = []
    for raw in reader:
        isin = str(raw.get("ISIN") or "").strip().upper()
        symbol = str(raw.get("TckrSymb") or "").strip().upper()
        series = str(raw.get("SctySrs") or "").strip().upper()
        dt_str = str(raw.get("TradDt") or "").strip()
        cls_str = str(raw.get("ClsPric") or "").strip()
        prv_str = str(raw.get("PrvsClsgPric") or "").strip()
        if not isin or not symbol or not dt_str or not cls_str:
            continue
        try:
            from chavanni.core.ledger.mutations import parse_event_decimal

            cls = parse_event_decimal("close price", cls_str)
            prv = parse_event_decimal("previous close", prv_str) if prv_str else None
        except (ValueError, InvalidOperation):
            continue
        if cls <= Decimal("0"):
            continue
        if prv is not None and prv <= Decimal("0"):
            prv = None
        try:
            td = datetime.strptime(dt_str[:10], "%Y-%m-%d").date()
        except ValueError:
            continue
        if td > today_ist():
            if stats is not None:
                stats["future_dated_rows_skipped"] = (
                    stats.get("future_dated_rows_skipped", 0) + 1
                )
            continue
        out.append(
            BhavcopyRow(
                trade_date=td,
                symbol=symbol,
                series=series,
                isin=isin,
                close_price=cls,
                prev_close=prv,
            )
        )
    return out


def _extract_csv_from_zip(zip_bytes: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        infos = [i for i in zf.infolist() if i.filename.lower().endswith(".csv")]
        if not infos:
            raise ValueError("Bhavcopy zip contains no CSV file.")
        info = infos[0]
        if info.file_size > MAX_ZIP_UNCOMPRESSED:
            raise ValueError(f"Bhavcopy CSV exceeds {MAX_ZIP_UNCOMPRESSED} byte cap.")
        chunks: list[bytes] = []
        total = 0
        with zf.open(info.filename) as member:
            while True:
                chunk = member.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_ZIP_UNCOMPRESSED:
                    raise ValueError("Decompressed Bhavcopy CSV exceeds cap.")
                chunks.append(chunk)
        return b"".join(chunks).decode("utf-8-sig", errors="replace")


def _upsert_price(conn: sqlite3.Connection, inst_id: int, r: BhavcopyRow) -> None:
    """Store the NSE close and previous close exactly as published; cleaning happens on load."""
    conn.execute(
        """
        INSERT INTO prices (instrument_id, as_of, source, price, prev_close, currency)
        VALUES (?, ?, 'nse_bhavcopy', ?, ?, 'INR')
        ON CONFLICT(instrument_id, as_of, source) DO UPDATE SET
            price = excluded.price,
            prev_close = excluded.prev_close
        """,
        (
            inst_id,
            r.trade_date.isoformat(),
            str(r.close_price),
            str(r.prev_close) if r.prev_close is not None else None,
        ),
    )


def _fetch_day(client: httpx.Client, d: date) -> httpx.Response:
    return client.get(NSE_BHAVCOPY_URL.format(ymd=d.strftime("%Y%m%d")))


def _load_no_data_days(conn: sqlite3.Connection) -> set[str]:
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (NO_DATA_DAYS_KEY,)).fetchone()
    if row is None:
        return set()
    try:
        vals = json.loads(str(row["value"]))
    except ValueError:
        return set()
    return {str(v) for v in vals} if isinstance(vals, list) else set()


def _load_empty_retries(conn: sqlite3.Connection) -> dict[str, int]:
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (EMPTY_RETRIES_KEY,)).fetchone()
    if row is None:
        return {}
    try:
        vals = json.loads(str(row["value"]))
    except ValueError:
        return {}
    if not isinstance(vals, dict):
        return {}
    out: dict[str, int] = {}
    for k, v in vals.items():
        try:
            n = int(v)
        except (TypeError, ValueError):
            continue
        if n > 0:
            out[str(k)] = n
    return out


def _save_feed_state(
    conn: sqlite3.Connection,
    *,
    add_no_data: set[str] | None = None,
    retry_updates: dict[str, int | None] | None = None,
    window_start: str | None = None,
) -> None:
    """Merge holiday and retry updates under one write lock so concurrent syncs keep both."""
    with write_tx(conn):
        now = datetime.now(UTC).isoformat()
        no_data = _load_no_data_days(conn)
        no_data |= add_no_data or set()
        if window_start:
            no_data = {k for k in no_data if k >= window_start}
        conn.execute(
            """
            INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (NO_DATA_DAYS_KEY, json.dumps(sorted(no_data)), now),
        )
        retries = _load_empty_retries(conn)
        retries.update(
            {k: v for k, v in (retry_updates or {}).items() if v is not None}
        )
        for k, v in (retry_updates or {}).items():
            if v is None:
                retries.pop(k, None)
        if window_start:
            retries = {k: v for k, v in retries.items() if k >= window_start}
        conn.execute(
            """
            INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (EMPTY_RETRIES_KEY, json.dumps(retries, sort_keys=True), now),
        )


def fill_bhavcopy_gaps(
    conn: sqlite3.Connection,
    client: httpx.Client,
    *,
    latest: date,
    gap_fill_days: int,
) -> dict[str, list[str]]:
    """Fetch missing weekday Bhavcopies before `latest` for instruments in the ledger.

    Looks back `gap_fill_days` calendar days (not before the first ledger event of a held stock).
    A day with no file (404) or with none of the held instruments in it is a market holiday or a
    day without data for us: it is recorded as "no data" in `app_settings` and not fetched again.
    Other failures (server errors, timeouts, broken zips) are reported and retried on the next run.
    Only held instruments get prices for gap days; the wider catalogue comes from the latest file.
    """
    out: dict[str, list[str]] = {"gaps_filled": [], "no_data_days": [], "gap_errors": []}
    matter = instruments_that_matter(conn).priced
    held: dict[str, sqlite3.Row] = {
        code: r
        for code, r in isin_map(conn).items()
        if r["kind"] in ("equity", "etf", "sgb") and int(r["id"]) in matter
    }
    if not held or gap_fill_days <= 0:
        return out
    first_row = conn.execute(
        f"""
        SELECT MIN(trade_date) AS d FROM ledger_events
        WHERE instrument_id IN ({",".join("?" * len(held))})
        """,
        [int(r["id"]) for r in held.values()],
    ).fetchone()
    start = latest - timedelta(days=gap_fill_days)
    if first_row and first_row["d"]:
        try:
            start = max(start, date.fromisoformat(str(first_row["d"])[:10]))
        except ValueError:
            pass
    held_ids = sorted({int(r["id"]) for r in held.values()})
    covered = {
        str(r["as_of"])
        for r in conn.execute(
            f"""
            SELECT DISTINCT as_of FROM prices
            WHERE source = 'nse_bhavcopy' AND as_of >= ? AND as_of < ?
              AND instrument_id IN ({",".join("?" * len(held_ids))})
            """,
            [start.isoformat(), latest.isoformat(), *held_ids],
        )
    }
    no_data = _load_no_data_days(conn)
    retries = _load_empty_retries(conn)
    added_no_data: set[str] = set()
    retry_updates: dict[str, int | None] = {}

    d = start
    while d < latest:
        day = d
        d += timedelta(days=1)
        key = day.isoformat()
        if day.weekday() >= 5 or key in covered or key in no_data:
            continue
        try:
            resp = _fetch_day(client, day)
        except httpx.HTTPError as exc:
            out["gap_errors"].append(f"{key}: {type(exc).__name__}")
            continue
        if resp.status_code == 404:
            # A later file exists, so this one would be published by now: no trading that day.
            no_data.add(key)
            added_no_data.add(key)
            retry_updates[key] = None
            out["no_data_days"].append(key)
            continue
        if resp.status_code != 200:
            out["gap_errors"].append(f"{key}: HTTP {resp.status_code}")
            continue
        try:
            rows = parse_bhavcopy_csv(_extract_csv_from_zip(resp.content))
        except (zipfile.BadZipFile, ValueError) as exc:
            out["gap_errors"].append(f"{key}: {exc}")
            continue
        if not rows:
            # A valid file with no rows can be a transient NSE problem: retry a few runs before
            # treating the day as a holiday, so a fixed file is fetched later.
            attempts = retries.get(key, 0) + 1
            if attempts >= EMPTY_BHAVCOPY_MAX_ATTEMPTS:
                no_data.add(key)
                added_no_data.add(key)
                retry_updates[key] = None
                out["no_data_days"].append(key)
            else:
                retries[key] = attempts
                retry_updates[key] = attempts
                out.setdefault("empty_file_retries", []).append(
                    f"{key}: empty file (attempt {attempts}/{EMPTY_BHAVCOPY_MAX_ATTEMPTS})"
                )
            continue
        if key in retries:
            retries.pop(key)
            retry_updates[key] = None
        ours = [r for r in rows if r.isin in held]
        if not ours:
            no_data.add(key)
            added_no_data.add(key)
            retry_updates[key] = None
            out["no_data_days"].append(key)
            continue
        with write_tx(conn):
            for r in ours:
                inst_row = held[r.isin]
                if inst_row["kind"] in ("equity", "etf") and r.series not in ("EQ", "BE", "SM", "ST", "BZ"):
                    continue
                _upsert_price(conn, int(inst_row["id"]), r)
        out["gaps_filled"].append(key)

    # Keep only days still inside the window so the state does not grow forever.
    window_start = (latest - timedelta(days=gap_fill_days)).isoformat()
    needs_prune = any(k < window_start for k in no_data) or any(
        k < window_start for k in retries
    )
    if added_no_data or retry_updates or needs_prune:
        _save_feed_state(
            conn,
            add_no_data=added_no_data,
            retry_updates=retry_updates,
            window_start=window_start,
        )
    return out


def sync_nse_bhavcopy(
    conn: sqlite3.Connection,
    http: httpx.Client | None = None,
    *,
    as_of: date | None = None,
    zip_bytes: bytes | None = None,
    max_lookback_days: int = 7,
    gap_fill_days: int = DEFAULT_GAP_FILL_DAYS,
) -> dict[str, object]:
    """Download the latest NSE CM UDiFF Bhavcopy, upsert prices, then fill recent gaps for held stocks.

    `data_date` in the result is the trading day of the latest file found, which can be days older
    than `as_of` when NSE has not published newer files.
    """
    target_date = as_of or today_ist()
    csv_text: str | None = None
    fetched_date: date | None = None
    gaps: dict[str, list[str]] = {"gaps_filled": [], "no_data_days": [], "gap_errors": []}

    own_client = False
    client: httpx.Client | None = None
    if zip_bytes is not None:
        csv_text = _extract_csv_from_zip(zip_bytes)
    else:
        own_client = http is None
        client = http or httpx.Client(timeout=30.0, follow_redirects=True, headers=BROWSER_HEADERS)
    try:
        if client is not None:
            for delta in range(max_lookback_days + 1):
                d = target_date - timedelta(days=delta)
                if d.weekday() >= 5:
                    continue
                resp = _fetch_day(client, d)
                if resp.status_code == 200 and len(resp.content) > 100:
                    try:
                        csv_text = _extract_csv_from_zip(resp.content)
                    except (zipfile.BadZipFile, ValueError):
                        continue
                    fetched_date = d
                    break

        if csv_text is None:
            raise RuntimeError(
                f"Could not download NSE CM Bhavcopy within {max_lookback_days} days of {target_date}"
            )

        stats: dict[str, int] = {"future_dated_rows_skipped": 0}
        rows = parse_bhavcopy_csv(csv_text, stats=stats)
        if not rows:
            raise ValueError(
                "The NSE Bhavcopy file has no usable rows; refusing to record it as a price sync."
            )
        prices_upserted = _upsert_latest(conn, rows)
        if client is not None and fetched_date is not None:
            gaps = fill_bhavcopy_gaps(conn, client, latest=fetched_date, gap_fill_days=gap_fill_days)
    finally:
        if own_client and client is not None:
            client.close()

    data_date = (fetched_date or (rows[0].trade_date if rows else target_date)).isoformat()
    return {
        "trade_date": data_date,
        "data_date": data_date,
        "parsed_rows": len(rows),
        "prices_upserted": prices_upserted,
        "future_dated_rows_skipped": stats["future_dated_rows_skipped"],
        **gaps,
    }


_NAME_STOPWORDS = frozenset(
    {"ltd", "limited", "the", "co", "company", "india", "inc", "plc", "corp", "corporation"}
)


def _name_tokens(value: str | None) -> set[str]:
    text = (value or "").replace("-", " ").replace("_", " ")
    return {
        token
        for token in "".join(ch.lower() if ch.isalnum() else " " for ch in text).split()
        if token not in _NAME_STOPWORDS
    }


def _normalize_ticker(value: str | None) -> str:
    text = (value or "").strip().upper()
    for suffix in ("-EQ", "-BE", ".NS", ".BO"):
        if text.endswith(suffix):
            text = text[: -len(suffix)]
    return text


def _upsert_latest(conn: sqlite3.Connection, rows: list[BhavcopyRow]) -> int:
    existing_by_isin: dict[str, sqlite3.Row] = isin_map(conn)

    # Price-file hints for Data Health: only an ISIN not in use whose whole name or exact
    # ticker fits a share still held (net units > 0). No price is stored for a share nobody holds.
    held_rows = conn.execute(
        """
        SELECT i.id, i.isin, i.ticker, i.exchange, i.name, i.kind,
               COALESCE(SUM(
                   CASE
                       WHEN le.event_type IN ('BUY', 'TRANSFER_IN', 'SWITCH_IN_MERGER',
                                              'OPENING_LOT', 'BONUS', 'SEGREGATION',
                                              'SGB_ISSUE', 'SWITCH_IN')
                           THEN ABS(CAST(le.quantity AS REAL))
                       WHEN le.event_type IN ('SELL', 'TRANSFER_OUT', 'SWITCH_OUT',
                                              'SWITCH_OUT_MERGER', 'REDEMPTION',
                                              'WITHDRAWAL')
                           THEN -ABS(CAST(le.quantity AS REAL))
                       ELSE 0
                   END
               ), 0) AS net_units
        FROM instruments i
        JOIN ledger_events le ON le.instrument_id = i.id
        WHERE le.event_type <> 'REVERSAL'
          AND NOT EXISTS (
              SELECT 1 FROM ledger_events r
              WHERE r.event_type = 'REVERSAL' AND r.related_event_id = le.id
          )
        GROUP BY i.id
        HAVING net_units > 0.00000001
        """
    ).fetchall()
    in_use_ids = {int(r["id"]) for r in held_rows}
    held_by_ticker: dict[str, list[sqlite3.Row]] = {}
    # Exact NSE ticker fallback is only for open NSE holdings that have no ISIN.
    # Keep all matches so duplicate tickers are treated as ambiguous, never guessed.
    held_nse_without_isin_by_ticker: dict[str, list[sqlite3.Row]] = {}
    held_names: list[tuple[str, sqlite3.Row]] = []
    held_isins: set[str] = set()
    held_group_ids: set[int] = set()
    for hr in held_rows:
        if hr["kind"] not in ("equity", "etf"):
            continue
        try:
            row_group = set(instrument_group_ids(conn, int(hr["id"])))
        except Exception:
            row_group = {int(hr["id"])}
        if len(row_group) > 1:
            # An already linked share needs no hint for another ISIN.
            continue
        if hr["isin"]:
            held_isins.add(str(hr["isin"]).strip().upper())
        ticker = _normalize_ticker(hr["ticker"])
        if ticker:
            held_by_ticker.setdefault(ticker, []).append(hr)
            if (
                not hr["isin"]
                and str(hr["exchange"] or "").strip().upper() == "NSE"
                and hr["kind"] in ("equity", "etf")
            ):
                held_nse_without_isin_by_ticker.setdefault(ticker, []).append(hr)
        full = re.sub(r"[^a-z0-9]+", "", str(hr["name"] or "").lower())
        if full:
            held_names.append((full, hr))
        held_group_ids.update(row_group)

    def feed_name_fits(symbol: str) -> bool:
        key = _normalize_ticker(symbol)
        if key and key in held_by_ticker:
            return True
        full = re.sub(r"[^a-z0-9]+", "", str(symbol or "").lower())
        if not full:
            return False
        return any(full == held_name for held_name, _hr in held_names)

    def record_candidate(r: BhavcopyRow, inst_id: int | None) -> None:
        if inst_id is not None and inst_id in in_use_ids:
            return
        if inst_id is not None:
            try:
                if set(instrument_group_ids(conn, int(inst_id))) & held_group_ids:
                    return
            except Exception:
                pass
        code = r.isin.strip().upper()
        if not code or code in held_isins:
            return
        if not feed_name_fits(r.symbol):
            return
        if inst_id is None:
            return
        conn.execute(
            """
            INSERT INTO price_feed_candidates (isin, ticker, name, trade_date, kind, source)
            VALUES (?, ?, ?, ?, 'equity', 'nse_bhavcopy')
            ON CONFLICT(isin, trade_date, source) DO UPDATE SET
                ticker = excluded.ticker,
                name = excluded.name
            """,
            (code, r.symbol, r.symbol, r.trade_date.isoformat()),
        )

    prices_upserted = 0
    with write_tx(conn):
        matter = instruments_that_matter(conn).priced
        for r in rows:
            # ISIN is authoritative. HDFC trade reports often omit it, though, and
            # their imported NSE holding is keyed by its trading symbol. Fall back only
            # to one exact, open NSE holding with no ISIN; never use fuzzy/name matching.
            inst_row = existing_by_isin.get(r.isin)
            if inst_row is None and r.series in ("EQ", "BE", "SM", "ST", "BZ"):
                ticker_matches = held_nse_without_isin_by_ticker.get(
                    _normalize_ticker(r.symbol), []
                )
                unique_matches = {int(match["id"]): match for match in ticker_matches}
                if len(unique_matches) == 1:
                    inst_row = next(iter(unique_matches.values()))
            if inst_row is None:
                # Store EQ/ETF/SGB catalog items only for EQ/BE series to keep DB lean
                if r.series not in ("EQ", "BE"):
                    continue
                is_etf = is_etf_instrument(
                    kind="equity", name=r.symbol, ticker=r.symbol, isin=r.isin
                )
                kind = "etf" if is_etf else "equity"
                cur = conn.execute(
                    """
                    INSERT INTO instruments (kind, isin, ticker, exchange, name, currency)
                    VALUES (?, ?, ?, 'NSE', ?, 'INR')
                    ON CONFLICT(isin) DO UPDATE SET
                        ticker = COALESCE(instruments.ticker, excluded.ticker)
                    """,
                    (kind, r.isin, r.symbol, r.symbol),
                )
                inst_id = int(cur.lastrowid) if cur.lastrowid else int(
                    isin_map(conn)[r.isin]["id"]
                )
                inserted_row = conn.execute(
                    "SELECT * FROM instruments WHERE id = ?",
                    (inst_id,),
                ).fetchone()
                if inserted_row is not None:
                    existing_by_isin[r.isin] = inserted_row
                    inst_row = inserted_row
            else:
                if inst_row["kind"] in ("equity", "etf") and r.series not in ("EQ", "BE", "SM", "ST", "BZ"):
                    continue
                inst_id = int(inst_row["id"])
                conn.execute(
                    "UPDATE instruments SET ticker = COALESCE(ticker, ?) WHERE id = ?",
                    (r.symbol, inst_id),
                )

            if inst_id in matter:
                _upsert_price(conn, inst_id, r)
                prices_upserted += 1
            record_candidate(r, inst_id)
    return prices_upserted
