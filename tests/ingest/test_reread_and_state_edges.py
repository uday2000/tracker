"""Reread state detection, scheme changes and merged cost edges. All PANs, names and statements are made up."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

import tests.ingest.test_import_guidance as ig
import tests.portfolio.test_nps_undo_and_costs as nps
from chavanni.core import clock
from chavanni.core.db.connect import write_tx
from chavanni.core.ledger.engine import load_ledger, replay_lots
from chavanni.core.ledger.models import ReplayResult
from chavanni.core.settings import set_app_settings

PAN = ig.PAN
D = Decimal


@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = datetime(2026, 12, 18, 6, 0, tzinfo=UTC)
    monkeypatch.setattr(clock, "now_utc", lambda: fixed)


ZERODHA_TIME_HEADER = (
    "symbol,isin,trade_date,exchange,segment,trade_type,quantity,price,trade_id,order_execution_time\n"
)


def _tradebook_with_times(rows: list[tuple[str, str, str, str, str, str, str, str]]) -> bytes:
    body = "".join(
        f"{sym},{isin},{day},NSE,EQ,{side},{qty},{price},{tid},{time}\n"
        for sym, isin, day, side, qty, price, tid, time in rows
    )
    return ZERODHA_TIME_HEADER.encode() + body.encode()


def _reread(client, import_file_id: int):
    return client.post(f"/api/imports/{import_file_id}/reread", headers=ig.ORIGIN)


def _commit_preview(client, body: dict):
    return client.post(
        "/api/imports/commit",
        json={"preview_token": body["preview_token"]},
        headers=ig.ORIGIN,
    )


def _import_tradebook(cfg, conn, raw: bytes, name: str) -> int:
    prev = ig.preview_import(conn, raw, name)
    res = ig.commit_import(
        conn,
        cfg,
        prev,
        raw,
        pan_confirmations={u.account_key: PAN for u in prev.unconfirmed_accounts},
    )
    return res.import_file_id


# 1. Two equal sales on one day at different prices swap the purchases they use.
def test_reread_sees_sale_amounts_swapping_which_purchase_each_sale_uses(tmp_path: Path) -> None:
    cfg, conn = ig.setup(tmp_path)
    buys = _tradebook_with_times(
        [
            ("HDFCBANK", ig.HDFC, "2024-01-10", "buy", "10", "10.00", "B1", ""),
            ("HDFCBANK", ig.HDFC, "2025-01-10", "buy", "10", "10.00", "B2", ""),
        ]
    )
    sale1 = ig.zerodha(("HDFCBANK", ig.HDFC, "2026-06-10", "sell", "10", "15.00", "S1"))
    sale2 = ig.zerodha(("HDFCBANK", ig.HDFC, "2026-06-10", "sell", "10", "25.00", "S2"))
    _import_tradebook(cfg, conn, buys, "buys.csv")
    first_sale_id = _import_tradebook(cfg, conn, sale1, "sale1.csv")
    _import_tradebook(cfg, conn, sale2, "sale2.csv")
    # Fixed same-day order by trade id (issue #138): re-reading the earlier sale no longer moves
    # it within the day, so nothing changes.
    with ig.client_for(cfg, conn) as client:
        prev = _reread(client, first_sale_id)
        assert prev.status_code == 200, prev.text
        body = prev.json()
        assert body["reread"]["nothing_changes"] is True, body["reread"]
        done = _commit_preview(client, body)
        assert done.status_code == 200, done.text
    conn.close()


@pytest.mark.parametrize(("first_units", "second_units"), [("10", "20"), ("10", "10")])
def test_reread_sees_swapped_purchases_of_one_day_before_february_2018(
    tmp_path: Path, first_units: str, second_units: str
) -> None:
    """The 2018 value is compared with each purchase's cost, so the swap changes the gain."""
    cfg, conn = ig.setup(tmp_path)
    buy1 = ig.zerodha(("HDFCBANK", ig.HDFC, "2016-02-10", "buy", first_units, "50.00", "B1"))
    buy2 = ig.zerodha(("HDFCBANK", ig.HDFC, "2016-02-10", "buy", second_units, "10.00", "B2"))
    sales = ig.zerodha(
        ("HDFCBANK", ig.HDFC, "2025-06-10", "sell", second_units, "60.00", "S1"),
        ("HDFCBANK", ig.HDFC, "2025-06-10", "sell", "10", "20.00", "S2"),
    )
    first_id = _import_tradebook(cfg, conn, buy1, "buy1.csv")
    _import_tradebook(cfg, conn, buy2, "buy2.csv")
    _import_tradebook(cfg, conn, sales, "sales.csv")
    with ig.client_for(cfg, conn) as client:
        prev = _reread(client, first_id)
        assert prev.status_code == 200, prev.text
        assert prev.json()["reread"]["nothing_changes"] is True
    conn.close()


@pytest.mark.parametrize(("first_units", "second_units"), [("10", "20"), ("10", "10")])
def test_reread_sees_swapped_purchases_of_one_day_when_a_split_follows(
    tmp_path: Path, first_units: str, second_units: str
) -> None:
    """After a split a gain counts from the split and a loss from the purchase, per pair."""
    cfg, conn = ig.setup(tmp_path)
    buy1 = ig.zerodha(("HDFCBANK", ig.HDFC, "2023-01-10", "buy", first_units, "50.00", "B1"))
    buy2 = ig.zerodha(("HDFCBANK", ig.HDFC, "2023-01-10", "buy", second_units, "10.00", "B2"))
    sales = ig.zerodha(
        ("HDFCBANK", ig.HDFC, "2025-06-10", "sell", str(2 * int(second_units)), "30.00", "S1"),
        ("HDFCBANK", ig.HDFC, "2025-06-10", "sell", "20", "10.00", "S2"),
    )
    first_id = _import_tradebook(cfg, conn, buy1, "buy1.csv")
    _import_tradebook(cfg, conn, buy2, "buy2.csv")
    with write_tx(conn):
        conn.execute(
            "INSERT INTO corporate_actions (instrument_id, action_kind, ex_date, ratio_num, "
            "ratio_den, source, created_at) VALUES ((SELECT id FROM instruments WHERE isin = ?), "
            "'SPLIT', '2025-03-03', '2', '1', 'manual', '2026-01-01')",
            (ig.HDFC,),
        )
    _import_tradebook(cfg, conn, sales, "sales.csv")
    with ig.client_for(cfg, conn) as client:
        prev = _reread(client, first_id)
        assert prev.status_code == 200, prev.text
        assert prev.json()["reread"]["nothing_changes"] is True
    conn.close()


def test_reread_sees_a_swap_of_many_units_with_nearly_the_same_price(tmp_path: Path) -> None:
    """₹50.00 and ₹50.04 are ₹0.004 a unit apart after a 10-for-1 split: ₹800 on 200,000 units."""
    cfg, conn = ig.setup(tmp_path)
    buy1 = ig.zerodha(("HDFCBANK", ig.HDFC, "2023-01-10", "buy", "10000", "50.00", "B1"))
    buy2 = ig.zerodha(("HDFCBANK", ig.HDFC, "2023-01-10", "buy", "20000", "50.04", "B2"))
    sales = ig.zerodha(
        ("HDFCBANK", ig.HDFC, "2025-06-10", "sell", "200000", "5.0035", "S1"),
        ("HDFCBANK", ig.HDFC, "2025-06-10", "sell", "100000", "5.001", "S2"),
    )
    first_id = _import_tradebook(cfg, conn, buy1, "buy1.csv")
    _import_tradebook(cfg, conn, buy2, "buy2.csv")
    with write_tx(conn):
        conn.execute(
            "INSERT INTO corporate_actions (instrument_id, action_kind, ex_date, ratio_num, "
            "ratio_den, source, created_at) VALUES ((SELECT id FROM instruments WHERE isin = ?), "
            "'SPLIT', '2025-03-03', '10', '1', 'manual', '2026-01-01')",
            (ig.HDFC,),
        )
    _import_tradebook(cfg, conn, sales, "sales.csv")
    with ig.client_for(cfg, conn) as client:
        prev = _reread(client, first_id)
        assert prev.status_code == 200, prev.text
        assert prev.json()["reread"]["nothing_changes"] is True
    conn.close()


def test_reread_sees_a_swap_of_many_small_sales(tmp_path: Path) -> None:
    """Every pair differs by less than half a paisa; 400 of them change the gain by ₹2."""
    cfg, conn = ig.setup(tmp_path)
    buys = [
        ig.zerodha(("HDFCBANK", ig.HDFC, "2023-01-10", "buy", units, price, f"B{units}{price}"))
        for units, price in (("1", "50.00"), ("20", "50.03"), ("20", "50.07"))
    ]
    sales = ig.zerodha(
        ("HDFCBANK", ig.HDFC, "2025-06-09", "sell", "10", "6.00", "S0"),
        *(("HDFCBANK", ig.HDFC, "2025-06-10", "sell", "1", "5.003", f"S1-{n}") for n in range(200)),
        *(("HDFCBANK", ig.HDFC, "2025-06-10", "sell", "1", "5.007", f"S2-{n}") for n in range(200)),
    )
    ids = [_import_tradebook(cfg, conn, raw, f"buy{n}.csv") for n, raw in enumerate(buys)]
    with write_tx(conn):
        conn.execute(
            "INSERT INTO corporate_actions (instrument_id, action_kind, ex_date, ratio_num, "
            "ratio_den, source, created_at) VALUES ((SELECT id FROM instruments WHERE isin = ?), "
            "'SPLIT', '2025-03-03', '10', '1', 'manual', '2026-01-01')",
            (ig.HDFC,),
        )
    _import_tradebook(cfg, conn, sales, "sales.csv")
    with ig.client_for(cfg, conn) as client:
        prev = _reread(client, ids[1])
        assert prev.status_code == 200, prev.text
        assert prev.json()["reread"]["nothing_changes"] is True
    conn.close()


@pytest.mark.parametrize(
    ("day", "count", "price"),
    [("2026-03-10", 5, "60.00"), ("2026-01-12", 9, "50.01")],  # the second: a gain of ₹0.01 or none
)
def test_reread_never_moves_a_gain_whose_cost_is_exactly_half_a_paisa(
    tmp_path: Path, day: str, count: int, price: str
) -> None:
    """One share costs ₹50.005: the order of the sales must not decide how that is rounded."""
    from chavanni.core.tax.gains import realized_gains

    cfg, conn = ig.setup(tmp_path)
    buy = ig.zerodha(("HDFCBANK", ig.HDFC, "2023-01-10", "buy", "401", "100.01", "B1"))
    sale = ig.zerodha(("HDFCBANK", ig.HDFC, day, "sell", "3", "61.00", "S0"))
    sales = ig.zerodha(
        *(("HDFCBANK", ig.HDFC, day, "sell", "1", price, f"S{n}") for n in range(1, count + 1))
    )
    _import_tradebook(cfg, conn, buy, "buy.csv")
    with write_tx(conn):
        conn.execute(
            "INSERT INTO corporate_actions (instrument_id, action_kind, ex_date, ratio_num, "
            "ratio_den, source, created_at) VALUES ((SELECT id FROM instruments WHERE isin = ?), "
            "'SPLIT', '2025-03-03', '2', '1', 'manual', '2026-01-01')",
            (ig.HDFC,),
        )
    first_id = _import_tradebook(cfg, conn, sale, "sale.csv")
    _import_tradebook(cfg, conn, sales, "sales.csv")

    def gains() -> list[tuple[str, Decimal]]:
        return sorted((str(r.section), r.gain) for r in realized_gains(load_ledger(conn), "2025-26", PAN).rows)

    before = gains()
    assert len(before) == count + 1
    with ig.client_for(cfg, conn) as client:
        prev = _reread(client, first_id)
        assert prev.status_code == 200, prev.text
        done = _commit_preview(client, prev.json())
        assert done.status_code == 200, done.text
    assert gains() == before
    conn.close()


def test_reread_compares_same_day_speculative_matches(tmp_path: Path) -> None:
    cfg, conn = ig.setup(tmp_path)
    file1 = _tradebook_with_times(
        [
            ("HDFCBANK", ig.HDFC, "2026-06-10", "buy", "5", "100.00", "B1", ""),
            ("HDFCBANK", ig.HDFC, "2026-06-10", "sell", "5", "200.00", "S1", "2026-06-10T15:00:00"),
        ]
    )
    file2 = _tradebook_with_times(
        [
            ("HDFCBANK", ig.HDFC, "2026-06-10", "buy", "5", "110.00", "B2", ""),
            ("HDFCBANK", ig.HDFC, "2026-06-10", "sell", "5", "300.00", "S2", "2026-06-10T11:00:00"),
        ]
    )
    fid1 = _import_tradebook(cfg, conn, file1, "spec1.csv")
    _import_tradebook(cfg, conn, file2, "spec2.csv")
    with ig.client_for(cfg, conn) as client:
        prev = _reread(client, fid1)
        assert prev.status_code == 200, prev.text
        body = prev.json()
        assert body["reread"]["nothing_changes"] is True, body["reread"]
    conn.close()


# 2. A difference in the last digits of a cost isn't a change; a real one, however small, is.
@pytest.mark.parametrize(("change", "same"), [("1E-25", True), ("0.001", False)])
def test_reread_view_ignores_only_noise_in_the_last_digits(
    tmp_path: Path, change: str, same: bool
) -> None:
    from chavanni.core.ingest.pipeline import reread

    cfg, conn = ig.setup(tmp_path)
    raw = ig.zerodha(("HDFCBANK", ig.HDFC, "2026-04-10", "buy", "3", "33.00", ""))
    _import_tradebook(cfg, conn, raw, "cost.csv")
    rep = replay_lots(load_ledger(conn))
    (lot,) = rep.open_lots

    def view(cost: Decimal) -> object:
        changed = ReplayResult(
            open_lots=[dataclasses.replace(lot, remaining_cost=cost)],
            closed_matches=[],
            cash_balances={},
            units_by_acc_inst=rep.units_by_acc_inst,
        )
        with patch.object(reread, "replay_lots", return_value=changed):
            return reread._ledger_view(conn)

    before, after = view(D("100") / 3), view(D("100") / 3 + D(change))
    assert (before.semantic() == after.semantic()) is same
    assert (reread._holding_changes(before, after) == ()) is same
    conn.close()


# 3. The fingerprint ignores what feeds write and keeps what a person or import writes.
def test_state_fingerprint_ignores_price_and_nav_refresh_writes(tmp_path: Path) -> None:
    from chavanni.core.db.connect import write_tx
    from chavanni.core.ingest.pipeline.reread import state_fingerprint

    cfg, conn = ig.setup(tmp_path)
    raw = ig.zerodha(("HDFCBANK", ig.HDFC, "2026-04-10", "buy", "10", "100.00", ""))
    _import_tradebook(cfg, conn, raw, "fp.csv")
    before = state_fingerprint(conn)

    # Every write the feed syncs make: instrument catalogue/classification columns, unused
    # catalogue instruments, portfolio holdings, official 2018 FMV, and feed-state settings.
    with write_tx(conn):
        conn.execute(
            "UPDATE instruments SET amfi_code = '999999', ticker = 'HDFCBANK', amc = 'AMC', "
            "category = 'Equity Scheme', sub_category = 'Large Cap', plan_type = 'direct', "
            "option_type = 'growth', sector = 'Financials', market_cap = 'Large Cap', "
            "metadata = json_set(metadata, '$.amfi_name', 'Official Name') WHERE isin = ?",
            (ig.HDFC,),
        )
        conn.execute(
            "INSERT INTO instruments (kind, isin, ticker, exchange, name) VALUES ('equity', 'INE000Z99999', 'NEWCO', 'NSE', 'New Co')"
        )
        conn.execute(
            "INSERT INTO nav_2018_01_31 (instrument_id, fmv, source) "
            "SELECT id, '123.45', 'casparser_isin' FROM instruments WHERE isin = ?",
            (ig.HDFC,),
        )
        conn.execute(
            "INSERT INTO mf_portfolio_holdings (scheme_id, month, holding_isin, holding_name, weight, source) "
            "SELECT id, '2026-11', 'INE000Z99999', 'New Co', '100.0000', 'india_mf_info' "
            "FROM instruments WHERE isin = ?",
            (ig.HDFC,),
        )
        conn.execute(
            "INSERT INTO app_settings (key, value, updated_at) VALUES "
            "('feed_state_nse_bhavcopy_no_data_days', '[\"2026-12-15\"]', '2026-12-18'), "
            "('feed_state_nse_bhavcopy_empty_retries', '{}', '2026-12-18')"
        )
    assert state_fingerprint(conn) == before

    # What a person or an import writes still changes it.
    with write_tx(conn):
        conn.execute(
            "UPDATE instruments SET metadata = json_set(metadata, '$.coupon_pct', '2.5') WHERE isin = ?",
            (ig.HDFC,),
        )
    assert state_fingerprint(conn) != before
    conn.execute("ROLLBACK") if conn.in_transaction else None

    # Restore a clean baseline and check a user FMV entry and a setting change.
    conn.close()
    cfg2, conn2 = ig.setup(tmp_path / "person")
    raw2 = ig.zerodha(("HDFCBANK", ig.HDFC, "2026-04-10", "buy", "10", "100.00", ""))
    _import_tradebook(cfg2, conn2, raw2, "fp2.csv")
    base2 = state_fingerprint(conn2)
    with write_tx(conn2):
        conn2.execute(
            "INSERT INTO nav_2018_01_31 (instrument_id, fmv, source) "
            "SELECT id, '120.00', 'user' FROM instruments WHERE isin = ?",
            (ig.HDFC,),
        )
    assert state_fingerprint(conn2) != base2
    base3 = state_fingerprint(conn2)
    set_app_settings(conn2, {"staleness_cas_days": "20"})
    assert state_fingerprint(conn2) != base3
    conn2.close()


# 4. Remembered skips include the partner row of a scheme change.
def _nps_csv_with_pairs(rows: list[tuple[str, str, str, str, str, str]]) -> str:
    body = []
    for scheme_code, asset, kind, qty, cid, _ignore in rows:
        manager = "HDFC Pension Funds" if asset in ("G", "A") else "SBI Pension Funds"
        body.append(
            nps._csv_row(
                scheme_code=scheme_code,
                name=f"SBI NPS Scheme {asset} Tier I",
                manager=manager,
                asset_class=asset,
                event_type=kind,
                day="2025-09-01",
                qty=qty,
                price="0",
                amount="0",
            ).rstrip("\n")
            + f",{cid}\n"
        )
    return nps.NPS_CSV_HEADER.rstrip("\n") + ",change_id\n" + "".join(body)


def test_skipped_before_sees_which_scheme_a_change_is_paired_with(tmp_path: Path) -> None:
    client = nps._client(nps._cfg(tmp_path))
    inst_e = nps._contribute(
        client, day="2025-01-11", qty="200", price="20", scheme_code="SM001003",
        asset_class="E", name="SBI NPS Scheme E Tier I",
    )["instrument_id"]
    nps._contribute(
        client, day="2025-01-11", qty="200", price="20", scheme_code="SM001005",
        asset_class="G", name="SBI NPS Scheme G Tier I", manager="HDFC Pension Funds",
    )
    ch1 = nps._change(
        client, from_instrument_id=inst_e, units_out="50", units_in="40", day="2025-09-01",
        to_scheme_code="SM001004", to_asset_class="C", to_manager="SBI Pension Funds",
    )
    assert ch1.status_code == 200, ch1.text
    inst_g = next(
        h["instrument_id"] for h in nps._holdings(client).values() if h["ticker"] == "SM001005"
    )
    ch2 = nps._change(
        client, from_instrument_id=inst_g, units_out="50", units_in="40", day="2025-09-01",
        to_scheme_code="SM001006", to_asset_class="A", to_manager="HDFC Pension Funds",
    )
    assert ch2.status_code == 200, ch2.text

    file_b = _nps_csv_with_pairs(
        [
            ("SM001003", "E", "TRANSFER_OUT", "50", "b1", ""),
            ("SM001004", "C", "TRANSFER_IN", "40", "b1", ""),
            ("SM001005", "G", "TRANSFER_OUT", "50", "b2", ""),
            ("SM001006", "A", "TRANSFER_IN", "40", "b2", ""),
        ]
    )
    _res, preview_b = nps._csv_import(client, file_b, "b.csv", resolution="skip")
    assert [d["status"] for d in preview_b["diff_events"]] == ["conflict"] * 4

    file_c = _nps_csv_with_pairs(
        [
            ("SM001003", "E", "TRANSFER_OUT", "50", "c1", ""),
            ("SM001006", "A", "TRANSFER_IN", "40", "c1", ""),
            ("SM001005", "G", "TRANSFER_OUT", "50", "c2", ""),
            ("SM001004", "C", "TRANSFER_IN", "40", "c2", ""),
        ]
    )
    r = client.post(
        "/api/imports/preview",
        files={"file": ("c.csv", file_c.encode(), "text/csv")},
        headers=nps.ORIGIN,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    conflicts = [d for d in body["diff_events"] if d["status"] == "conflict"]
    assert len(conflicts) == 4
    assert all(d["skipped_before"] is False for d in conflicts), conflicts


# 5. A CSV scheme change with a conflict and "replace" either stays whole or explains the choice.
def test_csv_scheme_change_both_replace_works_and_partial_replace_explains(tmp_path: Path) -> None:
    client = nps._client(nps._cfg(tmp_path))
    nps._contribute(client, day="2025-01-11", qty="200", price="20")

    def row(kind: str, code: str, asset: str, qty: str) -> str:
        return nps._csv_row(
            scheme_code=code, name=f"SBI NPS Scheme {asset} Tier I",
            manager="SBI Pension Funds", asset_class=asset, event_type=kind,
            day="2025-09-01", qty=qty, price="0", amount="0",
        )

    first = nps.NPS_CSV_HEADER + row("TRANSFER_OUT", "SM001003", "E", "50") + row("TRANSFER_IN", "SM001004", "C", "62")
    res1, _ = nps._csv_import(client, first, "first.csv")

    # Both new rows conflict with the existing change; replacing both keeps both changes whole.
    second = nps.NPS_CSV_HEADER + row("TRANSFER_OUT", "SM001003", "E", "50") + row("TRANSFER_IN", "SM001004", "C", "60")
    r = client.post(
        "/api/imports/preview",
        files={"file": ("second.csv", second.encode(), "text/csv")},
        headers=nps.ORIGIN,
    )
    assert r.status_code == 200, r.text
    prev2 = r.json()
    # Change only the incoming row's fingerprint by changing qty: the out row is a duplicate.
    partial = client.post(
        "/api/imports/commit",
        json={
            "preview_token": prev2["preview_token"],
            "pan_confirmations": {u["account_key"]: PAN for u in prev2["unconfirmed_accounts"]},
            "conflict_resolutions": {
                str(d["row_index"]): "replace_existing"
                for d in prev2["diff_events"]
                if d["status"] == "conflict"
            },
        },
        headers=nps.ORIGIN,
    )
    assert partial.status_code == 400, partial.text
    detail = partial.json()["detail"]
    assert "scheme change" in detail.lower()
    assert "both rows" in detail.lower()
    assert ("skip" in detail.lower() or "replace" in detail.lower())

    # Nothing was written by the refused commit.
    active = [e for e in nps._events(client) if e.get("nps_scheme_change")]
    assert len(active) == 2

    # Two conflicting rows (both changed) replaced together leave the new change whole.
    third = nps.NPS_CSV_HEADER + row("TRANSFER_OUT", "SM001003", "E", "49") + row("TRANSFER_IN", "SM001004", "C", "59")
    r = client.post(
        "/api/imports/preview",
        files={"file": ("third.csv", third.encode(), "text/csv")},
        headers=nps.ORIGIN,
    )
    assert r.status_code == 200, r.text
    prev3 = r.json()
    both = client.post(
        "/api/imports/commit",
        json={
            "preview_token": prev3["preview_token"],
            "pan_confirmations": {u["account_key"]: PAN for u in prev3["unconfirmed_accounts"]},
            "conflict_resolutions": {
                str(d["row_index"]): "replace_existing"
                for d in prev3["diff_events"]
                if d["status"] == "conflict"
            },
        },
        headers=nps.ORIGIN,
    )
    assert both.status_code == 200, both.text



# 12. Config.toml saved as UTF-16 or with a wrong type gives a plain message after restore.
@pytest.mark.parametrize(
    "config_bytes",
    [
        '[web]\nhostname = "made-up.test"\n'.encode("utf-16"),
        b'[web]\nhostname = 123\n',
        b'[web]\nallowed_origins = "not-a-list"\n',
        b'[web]\ncookie_secure = "yes"\n',
        b'[staleness_days]\ncas_cams = "not-a-number"\n',
        b"staleness_days = 5\n",
    ],
)
def test_invalid_config_after_restore_is_a_plain_message(tmp_path: Path, config_bytes: bytes) -> None:
    from chavanni.core.config import Config, ConfigError
    from chavanni.core.db.full_backup import create_full_backup_file, restore_full_backup

    src = ig.setup(tmp_path / "src")[0]
    conn = ig.setup.__globals__["connect_rw"](src.db_path)
    try:
        cfg_file = src.config_dir / "config.toml"
        cfg_file.write_bytes(config_bytes)
        backup = tmp_path / "cfg.chavanni-backup"
        create_full_backup_file(src, conn, "a long test passphrase 138", backup)
    finally:
        conn.close()
    dst = ig.setup(tmp_path / "dst")[0]
    # Restore completes, then reading the restored config fails with ConfigError, not a traceback.
    restore_full_backup(dst, backup, "a long test passphrase 138", allow_overwrite=True)
    with pytest.raises(ConfigError) as exc:
        Config.load(data_dir=dst.data_dir, config_dir=dst.config_dir)
    message = str(exc.value)
    assert "config.toml" in message
    assert "Fix or remove that file" in message
    # The restored database is intact.
    conn = ig.setup.__globals__["connect_rw"](dst.db_path)
    try:
        assert conn.execute("SELECT count(*) FROM pans").fetchone()[0] >= 0
    finally:
        conn.close()


def test_ledger_csv_utf16_without_bom_points_to_archive(tmp_path: Path) -> None:
    from chavanni.core.export_format import LEDGER_CSV_SPREADSHEET_MESSAGE
    from chavanni.core.ingest.models import IngestionError
    from chavanni.core.ledger_export import export_ledger_csv

    cfg, conn = ig.setup(tmp_path)
    raw = ig.zerodha(("HDFCBANK", ig.HDFC, "2026-04-10", "buy", "10", "100.00", ""))
    _import_tradebook(cfg, conn, raw, "csv.csv")
    csv_text = export_ledger_csv(conn)
    data = csv_text.encode("utf-16-le")
    before = list(conn.iterdump())
    with pytest.raises(IngestionError) as exc:
        ig.preview_import(conn, data, "chavanni_ledger.csv")
    assert str(exc.value) == LEDGER_CSV_SPREADSHEET_MESSAGE
    assert list(conn.iterdump()) == before
    conn.close()


def test_csv_trade_in_year_0001_is_a_plain_refusal_and_writes_nothing(tmp_path: Path) -> None:
    from chavanni.core.ingest.models import IngestionError

    cfg, conn = ig.setup(tmp_path)
    raw = ig.chavanni_file(
        ("TESTBROKER", PAN, "equity", ig.HDFC, "HDFCBANK", "HDFC Bank Ltd",
         "BUY", "0001-01-01", "10", "100", "1000", "0")
    )
    before = list(conn.iterdump())
    with pytest.raises(IngestionError) as exc:
        ig.preview_import(conn, raw, "year.csv")
    assert "1900" in str(exc.value)
    assert list(conn.iterdump()) == before
    # A tradebook row with such a date is refused with a plain message, never an OverflowError.
    zraw = ig.zerodha(("HDFCBANK", ig.HDFC, "0001-01-01", "buy", "10", "100.00", ""))
    with pytest.raises(IngestionError) as zexc:
        ig.preview_import(conn, zraw, "z.csv")
    assert "1900" in str(zexc.value)
    assert list(conn.iterdump()) == before
    conn.close()


# 13. Two secrets created at the same moment without a master.key both read the winner's key.
def test_concurrent_master_key_creation_reads_the_winner_never_replaces_it(tmp_path: Path) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from chavanni.core.config import Config
    from chavanni.core.db.connect import connect_rw
    from chavanni.core.db.migrate import migrate
    from chavanni.core.secrets import ensure_master_key, get_secret, load_master_key, set_secret

    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    barrier = threading.Barrier(8)

    def worker(idx: int) -> bytes:
        barrier.wait()
        return ensure_master_key(cfg)

    with ThreadPoolExecutor(max_workers=8) as pool:
        keys = list(pool.map(worker, range(8)))
    assert len(set(keys)) == 1
    keyfile = cfg.config_dir / "master.key"
    assert keyfile.read_bytes() == keys[0]
    assert load_master_key(cfg) == keys[0]
    # A second round leaves the winner's key unchanged.
    assert ensure_master_key(cfg) == keys[0]
    # Secrets written by another thread still decrypt with the one key.
    for i in range(4):
        set_secret(conn, cfg, f"name{i}", f"value{i}")
    assert get_secret(conn, cfg, "name1") == "value1"
    conn.close()


# 6. EPF/PPF withdrawals take contributions and interest out in proportion to the balance.
def test_epf_withdrawal_proportional_invested_and_gain_percentage(tmp_path: Path) -> None:
    cfg, conn = ig.setup(tmp_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Me', 1, '2026-01-01')",
            (PAN,),
        )
        mf_acc = conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
            "VALUES ('mf_folio', 'Made up', 'F1', ?, '2026-01-01')",
            (PAN,),
        ).lastrowid
        mf = conn.execute(
            "INSERT INTO instruments (kind, name, metadata) VALUES ('mutual_fund', 'Fund', '{}')"
        ).lastrowid
        ppf_acc = conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
            "VALUES ('ppf', 'Made up', 'P1', ?, '2026-01-01')",
            (PAN,),
        ).lastrowid
        ppf = conn.execute(
            "INSERT INTO instruments (kind, name, metadata) VALUES ('ppf', 'PPF', '{}')"
        ).lastrowid
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, "
            "quantity, price, amount, fees, source_kind, dedup_key, detail, created_at) "
            "VALUES ('BUY', ?, ?, '2026-01-10', '1', '100', '100', '0', 'manual', 'mf1', '{}', '2026-01-01')",
            (mf_acc, mf),
        )
        conn.execute(
            "INSERT INTO prices (instrument_id, as_of, source, price) VALUES (?, '2026-12-09', 'manual', '120')",
            (mf,),
        )
        for kind, day, amount, key in (
            ("CONTRIBUTION", "2026-01-10", "100", "p1"),
            ("INTEREST", "2026-03-31", "50", "p2"),
            ("WITHDRAWAL", "2026-07-01", "120", "p3"),
        ):
            conn.execute(
                "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, "
                "quantity, price, amount, fees, source_kind, dedup_key, detail, created_at) "
                "VALUES (?, ?, ?, ?, '1', ?, ?, '0', 'manual', ?, '{}', '2026-01-01')",
                (kind, ppf_acc, ppf, day, amount, amount, key),
            )
    with ig.client_for(cfg, conn) as client:
        holdings = {h["instrument_id"]: h for h in client.get("/api/holdings").json()}
        h = holdings[ppf]
        assert h["cost_basis"] == "20.00", h
        assert h["unrealized_gain"] == "10.00", h
        assert h["unrealized_gain_pct"] == "50.0", h
        ov = client.get("/api/overview").json()
        assert ov["total_invested"] == "120.00", ov
        assert ov["total_gain"] == "30.00", ov
        assert ov["total_gain_pct"] == "25.0", ov
    conn.close()


@pytest.mark.parametrize("kind", ["ppf", "epf"])
@pytest.mark.parametrize(
    ("rows", "worth", "invested"),
    [
        # More out than on record: the balance that day wasn't known, so neither is the split;
        # a withdrawal can't take out more than the balance, so the later deposit is 100.
        ([("CONTRIBUTION", "2024-04-10", 100), ("WITHDRAWAL", "2025-06-01", 120),
          ("CONTRIBUTION", "2025-07-01", 100)], 100, None),
        # A stated balance is the balance on its day; a later withdrawal counts from it.
        ([("CONTRIBUTION", "2024-04-10", 100), ("VALUATION", "2025-03-31", 200),
          ("WITHDRAWAL", "2025-06-01", 60)], 140, None),
        # Still not explained when other rows come in between.
        ([("CONTRIBUTION", "2024-04-10", 100), ("VALUATION", "2025-03-30", 200),
          ("INTEREST", "2025-03-31", 10), ("WITHDRAWAL", "2025-06-01", 60),
          ("VALUATION", "2025-06-02", 150)], 150, None),
        ([("CONTRIBUTION", "2024-04-10", 100), ("VALUATION", "2025-03-31", 200),
          ("CONTRIBUTION", "2025-04-10", 500), ("WITHDRAWAL", "2025-06-01", 60),
          ("VALUATION", "2025-06-02", 640)], 640, None),
        # Interest entered after the stated balance only adds to the balance; it does not explain
        # the 50 that the 150 stated balance lacked on its day: 150 + 50 = 200, less 120 = 80.
        ([("CONTRIBUTION", "2024-04-10", 100), ("VALUATION", "2025-03-30", 150),
          ("INTEREST", "2025-03-31", 50), ("WITHDRAWAL", "2025-06-01", 120)], 80, None),
        # A stated balance that the rows do explain changes nothing.
        ([("CONTRIBUTION", "2024-04-10", 100), ("INTEREST", "2025-03-31", 50),
          ("VALUATION", "2025-04-01", 150), ("WITHDRAWAL", "2025-06-01", 120)], 30, 20),
        # All of it out, then used again.
        ([("CONTRIBUTION", "2024-04-10", 100), ("INTEREST", "2025-03-31", 50),
          ("WITHDRAWAL", "2025-06-01", 150), ("CONTRIBUTION", "2025-07-01", 70)], 70, 70),
        # Interest on the day of the withdrawal comes first, whichever was entered first.
        ([("CONTRIBUTION", "2024-04-10", 100), ("WITHDRAWAL", "2025-03-31", 75),
          ("INTEREST", "2025-03-31", 50)], 75, 50),
    ],
)
def test_invested_is_known_only_when_the_rows_explain_the_balance(
    tmp_path: Path, kind: str, rows: list[tuple[str, str, int]], worth: int, invested: int | None
) -> None:
    cfg, conn = ig.setup(tmp_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Me', 1, '2026-01-01')",
            (PAN,),
        )
        acc = conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
            "VALUES (?, 'Made up', 'P1', ?, '2026-01-01')",
            (kind, PAN),
        ).lastrowid
        inst = conn.execute(
            "INSERT INTO instruments (kind, name, metadata) VALUES (?, 'Fund', '{}')", (kind,)
        ).lastrowid
        for n, (event_type, day, amount) in enumerate(rows):
            conn.execute(
                "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, "
                "quantity, price, amount, fees, source_kind, dedup_key, detail, created_at) "
                "VALUES (?, ?, ?, ?, '1', ?, ?, '0', 'manual', ?, '{}', '2026-01-01')",
                (event_type, acc, inst, day, str(amount), str(amount), f"k{n}"),
            )
    with ig.client_for(cfg, conn) as client:
        (h,) = client.get("/api/holdings").json()
        assert D(h["market_value"]) == worth, h
        if invested is None:
            assert h["cost_basis"] is None and h["unrealized_gain"] is None, h
        else:
            assert D(h["cost_basis"]) == invested, h
            assert D(h["unrealized_gain"]) == worth - invested, h
    conn.close()


def test_epf_unknown_invested_and_overview_known_gain_with_zero_cost(tmp_path: Path) -> None:
    cfg, conn = ig.setup(tmp_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Me', 1, '2026-01-01')",
            (PAN,),
        )
        acc = conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
            "VALUES ('epf', 'Made up', 'E1', ?, '2026-01-01')",
            (PAN,),
        ).lastrowid
        inst = conn.execute(
            "INSERT INTO instruments (kind, name, metadata) VALUES ('epf', 'EPF', '{}')"
        ).lastrowid
        # Interest-only account: gain is known (₹50), cost is 0 so percentage is undefined.
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, "
            "quantity, price, amount, fees, source_kind, dedup_key, detail, created_at) "
            "VALUES ('INTEREST', ?, ?, '2026-03-31', '1', '50', '50', '0', 'manual', 'i1', '{}', '2026-01-01')",
            (acc, inst),
        )
    with ig.client_for(cfg, conn) as client:
        ov = client.get("/api/overview").json()
        assert ov["total_gain"] == "50.00", ov
        assert ov["total_gain_pct"] is None
        assert "gain unknown until costs are entered" not in ov["lead_sentence"]
        assert "gain is ₹50" in ov["lead_sentence"], ov["lead_sentence"]
    # A withdrawal with no known balance to split from makes invested unknown, not negative.
    with write_tx(conn):
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, "
            "quantity, price, amount, fees, source_kind, dedup_key, detail, created_at) "
            "VALUES ('WITHDRAWAL', ?, ?, '2026-01-01', '1', '20', '20', '0', 'manual', 'w1', '{}', '2026-01-01')",
            (acc, inst),
        )
    with ig.client_for(cfg, conn) as client:
        h = next(x for x in client.get("/api/holdings").json() if x["instrument_id"] == inst)
        assert h["cost_basis"] is None and h["cost_known"] is False, h
        assert h["unrealized_gain"] is None, h
    conn.close()


# 7. Linked mergers and own transfers are not listed as unknown; Overview counts only real left-outs.
def test_linked_merger_data_health_and_overview_do_not_call_known_cost_unknown(tmp_path: Path) -> None:
    cfg, conn = ig.setup(tmp_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Me', 1, '2026-01-01')",
            (PAN,),
        )
        acc = conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
            "VALUES ('demat', 'CDSL', 'A1', ?, '2026-01-01')",
            (PAN,),
        ).lastrowid
        old = conn.execute(
            "INSERT INTO instruments (kind, isin, name) VALUES ('mutual_fund', 'INF000A01011', 'Old Fund')"
        ).lastrowid
        new = conn.execute(
            "INSERT INTO instruments (kind, isin, name) VALUES ('mutual_fund', 'INF000A01012', 'New Fund')"
        ).lastrowid
        rows = [
            ("BUY", old, "2024-01-10", "100", "10", "1000", "{}"),
            ("BUY", new, "2024-01-10", "50", "20", "1000", "{}"),
            ("SWITCH_OUT_MERGER", old, "2024-06-10", "100", "0", "0", json.dumps({"merger": True})),
            (
                "SWITCH_IN_MERGER",
                new,
                "2024-06-10",
                "100",
                "0",
                "0",
                json.dumps({"merger": True, "cost_known": False, "acquired_known": False}),
            ),
        ]
        for idx, (kind, inst, day, qty, px, amount, detail) in enumerate(rows):
            conn.execute(
                "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, "
                "quantity, price, amount, fees, source_kind, dedup_key, detail, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, '0', 'manual', ?, ?, '2026-01-01')",
                (kind, acc, inst, day, qty, px, amount, f"m{idx}", detail),
            )
        conn.execute(
            "INSERT INTO prices (instrument_id, as_of, source, price) VALUES (?, '2026-12-10', 'manual', '30')",
            (new,),
        )
    with ig.client_for(cfg, conn) as client:
        dh = client.get("/api/data-health").json()
        bad = [
            i
            for i in dh["items"]
            if i["subject_kind"] == "instrument"
            and i["code"] in ("cost_unknown", "purchase_date_unknown")
        ]
        assert bad == [], bad
        ov = client.get("/api/overview").json()
        assert ov["xirr_excluded_count"] == 0
        assert ov["xirr_pct"] is not None
        assert "leaves out" not in ov["lead_sentence"], ov["lead_sentence"]
    conn.close()


# 8. A CDSL bonus row changed to BUY at zero is a bonus like a CAS bonus row; an unpriced BUY is unknown.
def test_cdsl_bonus_changed_to_buy_zero_matches_cas_bonus_and_plain_zero_buy_is_unknown(
    tmp_path: Path,
) -> None:
    from chavanni.core.ledger.mutations import edit_event
    from chavanni.core.ledger.quality import is_bonus_credit
    from chavanni.core.tax.bonus_stripping import is_statement_bonus_credit_event
    from tests.support.corporate_action_world import World

    w = World(tmp_path)
    try:
        inst = w.instrument()
        cdsl = w.event(
            w.acc_a,
            inst,
            "TRANSFER_IN",
            "2025-06-03",
            "100",
            "0",
            detail={
                "cdsl_depository_txn": True,
                "narration": "Bonus Issue",
                "description": "Bonus Issue",
                "cost_known": True,
                "acquired_known": True,
            },
        )
        body = edit_event(w.conn, cdsl, event_type="BUY", price="0", amount="0")
        cas = w.event(
            w.acc_a,
            inst,
            "BUY",
            "2025-06-04",
            "50",
            "0",
            detail={"bonus_credit": True, "description": "Bonus"},
        )
        plain = w.event(w.acc_a, inst, "BUY", "2025-06-05", "10", "0")
        ledger = load_ledger(w.conn, as_of=date(2025, 6, 6))
        assert is_bonus_credit({"narration": "Bonus Issue"}) is True
        events = {e.id: e for e in ledger.events}
        assert is_statement_bonus_credit_event(events[body["id"]]) is True
        assert is_statement_bonus_credit_event(events[cas]) is True
        assert is_statement_bonus_credit_event(events[plain]) is False
        rep = replay_lots(ledger)
        by_event = {lot.lot_id: lot for lot in rep.open_lots if lot.lot_id in (body["id"], cas, plain)}
        # Both bonus rows are known nil-cost bonus credits, not purchases at a known ₹0.
        for eid in (body["id"], cas):
            lot = by_event[eid]
            assert lot.cost_known is True, (eid, lot)
            assert lot.remaining_cost == D("0") and lot.statement_bonus_credit_id is not None
        # A plain zero-cost BUY nobody priced never shows a known ₹0 cost.
        plain_lot = by_event[plain]
        assert plain_lot.cost_known is False and plain_lot.remaining_cost == D("0")
        h = next(x for x in client_holdings(w, inst))
        assert h.cost_known is False and h.cost_basis is None
    finally:
        w.conn.close()


def client_holdings(w, inst: int):
    from chavanni.core.ledger.engine import compute_holdings

    ledger = load_ledger(w.conn, as_of=date(2025, 6, 6))
    rep = replay_lots(ledger)
    rows = compute_holdings(ledger, rep, pan=NPS_PAN(w), bucket="all")
    return [h for h in rows if h.instrument_id == inst]


def NPS_PAN(w) -> str | None:
    from tests.support.corporate_action_world import PAN_A

    return PAN_A


# 10. A charge that cancels every unit carries its cost to the next contribution.
def test_nps_charge_cancelling_every_unit_carries_cost_to_next_contribution(tmp_path: Path) -> None:
    client = nps._client(nps._cfg(tmp_path))
    first = nps._contribute(client, day="2025-01-01", qty="10", price="20")
    inst = first["instrument_id"]
    charge = client.post(
        "/api/nps/charges",
        json={
            "pan": nps.PAN,
            "pran": nps.PRAN,
            "instrument_id": inst,
            "trade_date": "2025-02-01",
            "quantity": "10",
        },
        headers=nps.ORIGIN,
    )
    assert charge.status_code == 200, charge.text
    nps._contribute(client, day="2025-03-01", qty="10", price="25")
    nps._set_nav(client, inst, "25")
    h = nps._holdings(client)[inst]
    assert h["units"] == "10.0000"
    assert h["cost_basis"] == "450.00", h
    assert h["market_value"] == "250.00"
    assert h["unrealized_gain"] == "-200.00", h
    ov = client.get("/api/overview").json()
    assert ov["total_invested"] == "450.00"
    assert ov["total_gain"] == "-200.00"


# 11. NPS Data Health: one cause through a chain, and no Enter cost link on a known contribution.
def test_nps_shortage_through_two_scheme_changes_shows_one_working_cause(tmp_path: Path) -> None:
    client = nps._client(nps._cfg(tmp_path))
    inst_e = nps._contribute(
        client, day="2025-01-01", qty="50", price="20", name="Old E"
    )["instrument_id"]
    ch1 = nps._change(
        client,
        from_instrument_id=inst_e,
        units_out="60",
        units_in="60",
        day="2026-01-10",
        to_scheme_code="SM001004",
        to_asset_class="C",
        to_manager="SBI Pension Funds",
        confirm_shortfall=True,
    )
    assert ch1.status_code == 200, ch1.text
    inst_c = ch1.json()["to_instrument_id"]
    ch2 = nps._change(
        client,
        from_instrument_id=inst_c,
        units_out="60",
        units_in="60",
        day="2026-02-10",
        to_scheme_code="SM001005",
        to_asset_class="G",
        to_manager="HDFC Pension Funds",
        confirm_shortfall=True,
    )
    assert ch2.status_code == 200, ch2.text
    inst_g = ch2.json()["to_instrument_id"]
    for iid in (inst_e, inst_c, inst_g):
        nps._set_nav(client, iid)
    dh = client.get("/api/data-health").json()
    causes = [
        i
        for i in dh["items"]
        if i["subject_kind"] == "instrument"
        and i["code"] in ("cost_unknown", "purchase_date_unknown", "unmatched_disposal", "disposal_value_unknown")
    ]
    assert len(causes) == 1, causes
    item = causes[0]
    assert "Old E" in (item.get("detail") or "")
    assert "contribution" in (item.get("detail") or "").lower()
    assert item.get("link_path") and "edit_event" not in item["link_path"]


def test_nps_charge_of_unknown_cost_does_not_offer_edit_on_known_contribution(tmp_path: Path) -> None:
    client = nps._client(nps._cfg(tmp_path))
    inst_e = nps._contribute(
        client, day="2025-01-01", qty="50", price="20", name="Old E"
    )["instrument_id"]
    ch = nps._change(
        client,
        from_instrument_id=inst_e,
        units_out="60",
        units_in="60",
        day="2025-02-10",
        to_scheme_code="SM001004",
        to_asset_class="C",
        to_manager="SBI Pension Funds",
        confirm_shortfall=True,
    )
    assert ch.status_code == 200, ch.text
    inst_c = ch.json()["to_instrument_id"]
    contribution = nps._contribute(
        client,
        day="2025-06-01",
        qty="100",
        price="30",
        scheme_code="SM001004",
        asset_class="C",
        name="SBI NPS Scheme C Tier I",
        manager="SBI Pension Funds",
    )
    charge = client.post(
        "/api/nps/charges",
        json={
            "pan": nps.PAN,
            "pran": nps.PRAN,
            "instrument_id": inst_c,
            "trade_date": "2026-02-10",
            "quantity": "60",
        },
        headers=nps.ORIGIN,
    )
    assert charge.status_code == 200, charge.text
    for iid in (inst_e, inst_c):
        nps._set_nav(client, iid)
    lots = [x for x in client.get("/api/lots").json() if x["instrument_id"] == inst_c]
    assert len(lots) == 1
    lot = lots[0]
    assert lot["cost_known"] is False and lot["cost_unknown_from_charge"] is True
    assert lot["event_id"] == contribution["event_id"]
    dh = client.get("/api/data-health").json()
    # The cause is the missing contribution in Old E, not an edit prompt for C's known contribution.
    enter_cost = [
        i
        for i in dh["items"]
        if i["subject_kind"] == "instrument" and i.get("link_label") == "Enter cost & date"
    ]
    assert enter_cost == [], enter_cost
    cause = next(
        i for i in dh["items"] if i["code"] == "unmatched_disposal" and i["subject_kind"] == "instrument"
    )
    assert "Old E" in (cause.get("detail") or "")


def test_linked_own_transfer_data_health_does_not_call_known_cost_unknown(tmp_path: Path) -> None:
    cfg, conn = ig.setup(tmp_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Me', 1, '2026-01-01')",
            (PAN,),
        )
        a1 = conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
            "VALUES ('demat', 'CDSL', 'A1', ?, '2026-01-01')",
            (PAN,),
        ).lastrowid
        a2 = conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
            "VALUES ('demat', 'CDSL', 'A2', ?, '2026-01-01')",
            (PAN,),
        ).lastrowid
        inst = conn.execute(
            "INSERT INTO instruments (kind, isin, name) VALUES ('equity', 'INE000A01011', 'Alpha Ltd')"
        ).lastrowid
        rows = [
            ("BUY", a1, "2024-01-10", "100", "10", "1000", "{}"),
            ("TRANSFER_OUT", a1, "2024-06-10", "100", "0", "0", "{}"),
            (
                "TRANSFER_IN",
                a2,
                "2024-06-10",
                "100",
                "0",
                "0",
                json.dumps({"cost_known": False, "acquired_known": False}),
            ),
        ]
        for idx, (kind, acc, day, qty, px, amount, detail) in enumerate(rows):
            conn.execute(
                "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, "
                "quantity, price, amount, fees, source_kind, dedup_key, detail, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, '0', 'manual', ?, ?, '2026-01-01')",
                (kind, acc, inst, day, qty, px, amount, f"t{idx}", detail),
            )
        conn.execute(
            "INSERT INTO prices (instrument_id, as_of, source, price) VALUES (?, '2026-12-10', 'manual', '30')",
            (inst,),
        )
    with ig.client_for(cfg, conn) as client:
        dh = client.get("/api/data-health").json()
        bad = [
            i
            for i in dh["items"]
            if i["subject_kind"] == "instrument"
            and i["code"] in ("cost_unknown", "purchase_date_unknown")
        ]
        assert bad == [], bad
        ov = client.get("/api/overview").json()
        assert ov["xirr_excluded_count"] == 0
        assert "leaves out" not in ov["lead_sentence"], ov["lead_sentence"]
    conn.close()
