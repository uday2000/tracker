"""Issue #150: a second person's account with the same name must not go to the first person.

All names, PANs and statements here are made up.
"""

from __future__ import annotations

import contextlib
import json
import random
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from casparser.enums import CASFileType, FileType
from casparser.types import (
    CASData,
    DematAccount,
    DematOwner,
    Equity,
    Folio,
    InvestorInfo,
    MutualFund,
    NSDLCASData,
    Scheme,
    SchemeValuation,
    StatementPeriod,
)
from fastapi.testclient import TestClient

from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ingest.models import IngestionError
from chavanni.core.ingest.pipeline import (
    commit_import,
    commit_reread_import,
    preview_import,
    reread_import_preview,
    reverse_import,
)
from chavanni.core.ledger.engine import compute_holdings, load_ledger, replay_lots
from chavanni.core.ledger_export import export_ledger_archive
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN = "ABCDE1234F"
OTHER_PAN = "QQQQQ1111Q"
SAME_LAST_PAN = "QQQQQ1234F"  # privacy-scan: allow
SAME_LAST_PAN_2 = "ZZZZZ1234F"  # privacy-scan: allow
HDFC = "INE040A01034"
REL = "INE002A01018"
ORIGIN = {"Origin": "https://localhost"}
CHAVANNI_HEADER = (
    "account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees\n"
)
ZERODHA_HEADER = (
    "symbol,isin,trade_date,exchange,segment,trade_type,quantity,price,trade_id\n"
)


def setup(path: Path) -> tuple[Config, object]:
    cfg = Config.load(data_dir=path / "data", config_dir=path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    return cfg, connect_rw(cfg.db_path)


def client_for(cfg: Config, conn) -> TestClient:
    sess = create_session(conn, scope="full")
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return client


def chavanni(*rows: tuple[str, ...]) -> bytes:
    return CHAVANNI_HEADER.encode() + b"".join(
        (",".join(str(x) for x in row) + "\n").encode() for row in rows
    )


def equity_row(
    account: str,
    pan: str,
    quantity: str,
    day: str,
    *,
    isin: str = HDFC,
    ticker: str = "HDFCBANK",
    name: str = "HDFC Bank Ltd",
    kind: str = "equity",
) -> tuple[str, ...]:
    amount = str(Decimal(quantity) * Decimal("100"))
    return (
        account,
        pan,
        kind,
        isin,
        ticker,
        name,
        "BUY",
        day,
        quantity,
        "100",
        amount,
        "0",
    )


def zerodha(pan: str | None, *rows: tuple[str, str, str, str, str, str, str]) -> bytes:
    header = ZERODHA_HEADER
    if pan is not None:
        header = f"Tradebook for {pan[:2]}1234\n" + header
    body = b"".join(
        f"{sym},{isin},{day},NSE,EQ,{side},{qty},{price},{tid}\n".encode()
        for sym, isin, day, side, qty, price, tid in rows
    )
    return header.encode() + body


def import_file(
    conn,
    cfg,
    raw: bytes,
    name: str,
    *,
    pan: str | None = None,
    pan_for_account: dict[str, str] | None = None,
    force_reparse: bool = False,
    cas_model=None,
):
    ctx = (
        patch(
            "chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf",
            return_value=cas_model,
        )
        if cas_model is not None
        else contextlib.nullcontext()
    )
    with ctx:
        prev = preview_import(conn, raw, name, force_reparse=force_reparse)
        confirmations: dict[str, str] = {}
        for u in prev.unconfirmed_accounts:
            value = (pan_for_account or {}).get(u.account_key) or pan
            if value:
                confirmations[u.account_key] = value
        answers = {g.group_key: "add" for g in prev.depository_groups if g.needs_answer}
        result = commit_import(
            conn,
            cfg,
            prev,
            raw,
            pan_confirmations=confirmations,
            depository_answers=answers or None,
            force_reparse=force_reparse,
        )
    return prev, result


def units(conn, isin: str = HDFC, pan: str | None = None) -> Decimal:
    ledger = load_ledger(conn)
    rep = replay_lots(ledger)
    return sum(
        (h.units for h in compute_holdings(ledger, rep, pan=pan) if h.isin == isin),
        Decimal("0"),
    )


def active_accounts(conn) -> list[tuple[int, str, str, str, str | None]]:
    return [
        (int(r["id"]), r["kind"], r["institution"], r["external_id"], r["owner_pan"])
        for r in conn.execute(
            "SELECT id, kind, institution, external_id, owner_pan FROM accounts "
            "WHERE status = 'active' ORDER BY id"
        )
    ]


def counts(conn) -> tuple[int, int, int, int]:
    return (
        conn.execute("SELECT count(*) FROM accounts").fetchone()[0],
        conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0],
        conn.execute("SELECT count(*) FROM import_files").fetchone()[0],
        conn.execute("SELECT count(*) FROM statement_snapshots").fetchone()[0],
    )


def _summary_cas(
    day: str,
    folio: str,
    units_qty: int,
    *,
    pan: str,
    cost: int | None = None,
    isin: str = "INF879O01027",
) -> CASData:
    close = Decimal(units_qty)
    nav = Decimal("88")
    scheme = Scheme(
        scheme="Made Up Fund - Direct Plan - Growth",
        rta_code="PP001",
        rta="CAMS",
        isin=isin,
        amfi="122639",
        open=Decimal("0"),
        close=close,
        close_calculated=close,
        valuation=SchemeValuation(
            date=day,
            nav=nav,
            cost=Decimal(str(cost if cost is not None else units_qty * 80)),
            value=close * nav,
        ),
        transactions=[],
    )
    return CASData(
        statement_period=StatementPeriod(**{"from": "2025-01-01", "to": day}),
        investor_info=InvestorInfo(
            name="Aarav Sharma", email="a@example.com", address="Bengaluru", mobile="9999999999"
        ),
        cas_type=CASFileType.SUMMARY,
        file_type=FileType.CAMS,
        folios=[
            Folio(
                folio=folio,
                amc="PPFAS Mutual Fund",
                name="Aarav Sharma",
                PAN=pan,
                schemes=[scheme],
            )
        ],
    )


def _demat_cas(
    day: str,
    *,
    bo_id: str = "1208160012345678",
    owners: list[DematOwner],
    shares: int = 10,
    file_type: FileType = FileType.CDSL,
    funds: list[dict[str, object]] | None = None,
) -> NSDLCASData:
    dp_id = bo_id[:8]
    client_id = bo_id[8:]
    return NSDLCASData(
        statement_period=StatementPeriod(**{"from": "2025-01-01", "to": day}),
        investor_info=InvestorInfo(
            name="Aarav Sharma", email="a@example.com", address="Bengaluru", mobile="9999999999"
        ),
        file_type=file_type,
        accounts=[
            DematAccount(
                name="Zerodha Broking",
                type="CDSL Demat Account",
                dp_id=dp_id,
                client_id=client_id,
                folios=1,
                balance=Decimal(shares) * Decimal("1780"),
                owners=owners,
                equities=[
                    Equity(
                        name="HDFC Bank Ltd",
                        isin=HDFC,
                        num_shares=Decimal(shares),
                        price=Decimal("1780"),
                        value=Decimal(shares) * Decimal("1780"),
                        symbol="HDFCBANK",
                        exchange="NSE",
                    )
                ],
                mutual_funds=[],
                bonds=[],
            )
        ],
    )


def _mf_pseudo_cas(
    day: str,
    folio: str | None,
    units_qty: int,
    *,
    pan: str,
    isin: str,
    demat_bo: str | None = None,
    amfi: str = "122639",
    name: str = "Made Up Fund - Direct Plan - Growth",
) -> NSDLCASData:
    mf = MutualFund(
        name=name,
        isin=isin,
        amfi=amfi,
        type="Equity Scheme",
        balance=Decimal(units_qty),
        nav=Decimal("88"),
        value=Decimal(units_qty) * Decimal("88"),
        **({"folio": folio} if folio is not None else {}),
    )
    accounts = [
        DematAccount(
            name="Mutual Fund Folios",
            type="Mutual Fund Folios",
            dp_id="",
            client_id="",
            folios=1,
            balance=Decimal(units_qty) * Decimal("88"),
            owners=[DematOwner(name="Aarav Sharma", PAN=pan)],
            equities=[],
            mutual_funds=[mf],
            bonds=[],
        )
    ]
    if demat_bo:
        accounts.insert(
            0,
            DematAccount(
                name="Zerodha Broking",
                type="CDSL Demat Account",
                dp_id=demat_bo[:8],
                client_id=demat_bo[8:],
                folios=1,
                balance=Decimal("17800"),
                owners=[DematOwner(name="Aarav Sharma", PAN=pan)],
                equities=[
                    Equity(
                        name="HDFC Bank Ltd",
                        isin=HDFC,
                        num_shares=Decimal("10"),
                        price=Decimal("1780"),
                        value=Decimal("17800"),
                        symbol="HDFCBANK",
                        exchange="NSE",
                    )
                ],
                mutual_funds=[],
                bonds=[],
            ),
        )
    return NSDLCASData(
        statement_period=StatementPeriod(**{"from": "2025-01-01", "to": day}),
        investor_info=InvestorInfo(
            name="Aarav Sharma", email="a@example.com", address="Bengaluru", mobile="9999999999"
        ),
        file_type=FileType.CDSL,
        accounts=accounts,
    )


def _dpc9(bo: str, pan: str, qty: int, day: str = "23-11-2026") -> bytes:
    return (
        f"01~{bo}~{pan}~30-11-2026\n"
        f"05~{HDFC}~HDFCBANK~CR~{day}~{qty}~0\n"
        f"04~{HDFC}~HDFCBANK~{qty}~{qty * 100}~30-11-2026\n"
    ).encode()


# --------------------------------------------------------------------------------------
# The issue story: same account name, two people
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_same_account_name_gives_each_person_their_own_in_either_order(
    tmp_path: Path, order: tuple[int, int]
) -> None:
    cfg, conn = setup(tmp_path)
    files = [
        (chavanni(equity_row("HOME-1", PAN, "10", "2026-04-10")), "asha.csv", PAN),
        (chavanni(equity_row("HOME-1", OTHER_PAN, "4", "2026-04-11")), "ravi.csv", OTHER_PAN),
    ]
    for idx in order:
        raw, name, pan = files[idx]
        import_file(conn, cfg, raw, name, pan=pan)

    assert units(conn, HDFC, PAN) == Decimal("10")
    assert units(conn, HDFC, OTHER_PAN) == Decimal("4")
    accs = active_accounts(conn)
    first_pan, second_pan = (PAN, OTHER_PAN) if order == (0, 1) else (OTHER_PAN, PAN)
    assert any(a[3] == "HOME-1" and a[4] == first_pan for a in accs)
    assert any(
        a[3] == f"HOME-1-{second_pan[-4:]}" and a[4] == second_pan for a in accs
    )
    assert len(accs) == 2
    conn.close()


def test_same_account_name_confirmed_pan_without_pan_column(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    first = chavanni(equity_row("HOME-1", PAN, "10", "2026-04-10"))
    import_file(conn, cfg, first, "asha.csv", pan=PAN)

    second = chavanni(equity_row("HOME-1", "", "4", "2026-04-11"))
    prev = preview_import(conn, second, "ravi.csv")
    key = prev.unconfirmed_accounts[0].account_key
    # The user chooses Ravi's PAN; the account name is already Asha's.
    preview_with_pan = preview_import(conn, second, "ravi.csv", pan_confirmations={key: OTHER_PAN})
    assert preview_with_pan.unconfirmed_accounts[0].existing_pan is None
    assert preview_with_pan.unconfirmed_accounts[0].detected_pan is None
    assert preview_with_pan.unconfirmed_accounts[0].external_id == "HOME-1-111Q"
    commit_import(conn, cfg, preview_with_pan, second, pan_confirmations={key: OTHER_PAN})
    assert units(conn, HDFC, PAN) == Decimal("10")
    assert units(conn, HDFC, OTHER_PAN) == Decimal("4")
    conn.close()


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_same_account_name_in_one_batch_preview_then_commit(
    tmp_path: Path, order: tuple[int, int]
) -> None:
    cfg, conn = setup(tmp_path)
    files = [
        (chavanni(equity_row("HOME-1", PAN, "10", "2026-04-10")), "asha.csv", PAN),
        (chavanni(equity_row("HOME-1", OTHER_PAN, "4", "2026-04-11")), "ravi.csv", OTHER_PAN),
    ]
    previews = []
    for raw, name, pan in files:
        prev = preview_import(conn, raw, name)
        key = prev.unconfirmed_accounts[0].account_key
        previews.append((prev, raw, key, pan))
    for idx in order:
        prev, raw, key, pan = previews[idx]
        commit_import(conn, cfg, prev, raw, pan_confirmations={key: pan})
    assert units(conn, HDFC, PAN) == Decimal("10")
    assert units(conn, HDFC, OTHER_PAN) == Decimal("4")
    conn.close()


# --------------------------------------------------------------------------------------
# Undo, re-read and a later file finding the same account
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("import_order", "undo_idx"),
    [((0, 1), 0), ((0, 1), 1), ((1, 0), 0), ((1, 0), 1)],
)
def test_undo_leaves_the_other_person_and_reimport_uses_the_same_account(
    tmp_path: Path, import_order: tuple[int, int], undo_idx: int
) -> None:
    cfg, conn = setup(tmp_path)
    files = [
        (chavanni(equity_row("HOME-1", PAN, "10", "2026-04-10")), "asha.csv", PAN),
        (chavanni(equity_row("HOME-1", OTHER_PAN, "4", "2026-04-11")), "ravi.csv", OTHER_PAN),
    ]
    ids: dict[int, int] = {}
    for idx in import_order:
        raw, name, pan = files[idx]
        _, res = import_file(conn, cfg, raw, name, pan=pan)
        ids[idx] = res.import_file_id
    before_accounts = active_accounts(conn)
    other_idx = 1 - undo_idx
    other_account = next(a for a in before_accounts if a[4] == files[other_idx][2])
    other_rows = conn.execute(
        "SELECT id, account_id, quantity FROM ledger_events WHERE account_id = ? AND event_type != 'REVERSAL' ORDER BY id",
        (other_account[0],),
    ).fetchall()

    reverse_import(conn, ids[undo_idx])

    assert units(conn, HDFC, files[undo_idx][2]) == Decimal("0")
    assert units(conn, HDFC, files[other_idx][2]) == Decimal(
        "10" if other_idx == 0 else "4"
    )
    after_accounts = active_accounts(conn)
    assert after_accounts == before_accounts
    assert other_account in after_accounts
    after_other_rows = conn.execute(
        "SELECT id, account_id, quantity FROM ledger_events WHERE account_id = ? AND event_type != 'REVERSAL' ORDER BY id",
        (other_account[0],),
    ).fetchall()
    assert [tuple(r) for r in after_other_rows] == [tuple(r) for r in other_rows]

    # Importing the undone file again finds the same account it used before.
    raw, name, pan = files[undo_idx]
    _, again = import_file(conn, cfg, raw, name, pan=pan)
    assert active_accounts(conn) == before_accounts
    again_account = next(a for a in active_accounts(conn) if a[4] == pan)
    assert again_account[0] == next(
        a[0] for a in before_accounts if a[4] == pan
    )
    assert units(conn, HDFC, PAN) == Decimal("10")
    assert units(conn, HDFC, OTHER_PAN) == Decimal("4")
    conn.close()


@pytest.mark.parametrize("which", [0, 1])
def test_reread_of_either_file_keeps_both_people(tmp_path: Path, which: int) -> None:
    cfg, conn = setup(tmp_path)
    files = [
        (chavanni(equity_row("HOME-1", PAN, "10", "2026-04-10")), "asha.csv", PAN),
        (chavanni(equity_row("HOME-1", OTHER_PAN, "4", "2026-04-11")), "ravi.csv", OTHER_PAN),
    ]
    ids = []
    for raw, name, pan in files:
        _, res = import_file(conn, cfg, raw, name, pan=pan)
        ids.append(res.import_file_id)
    before_accounts = active_accounts(conn)
    with client_for(cfg, conn) as client:
        r = client.post(f"/api/imports/{ids[which]}/reread", headers=ORIGIN)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["reread"]["nothing_changes"] is True, body
        done = client.post(
            "/api/imports/commit",
            json={"preview_token": body["preview_token"]},
            headers=ORIGIN,
        )
        assert done.status_code == 200, done.text
    assert active_accounts(conn) == before_accounts
    assert units(conn, HDFC, PAN) == Decimal("10")
    assert units(conn, HDFC, OTHER_PAN) == Decimal("4")
    conn.close()


def test_later_file_for_the_same_person_finds_the_same_account(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    import_file(conn, cfg, chavanni(equity_row("HOME-1", PAN, "10", "2026-04-10")), "a1.csv", pan=PAN)
    import_file(
        conn, cfg, chavanni(equity_row("HOME-1", OTHER_PAN, "4", "2026-04-11")), "r1.csv", pan=OTHER_PAN
    )
    import_file(
        conn, cfg, chavanni(equity_row("HOME-1", OTHER_PAN, "6", "2026-04-12")), "r2.csv", pan=OTHER_PAN
    )
    accs = active_accounts(conn)
    assert len(accs) == 2
    assert units(conn, HDFC, PAN) == Decimal("10")
    assert units(conn, HDFC, OTHER_PAN) == Decimal("10")
    conn.close()


# --------------------------------------------------------------------------------------
# Same last four characters and Zerodha's existing rule
# --------------------------------------------------------------------------------------


def test_three_people_with_the_same_last_four_characters(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    pans = [PAN, SAME_LAST_PAN, SAME_LAST_PAN_2]
    for i, pan in enumerate(pans):
        import_file(
            conn,
            cfg,
            chavanni(equity_row("HOME-1", pan, str(i + 1), f"2026-04-1{i}")),
            f"f{i}.csv",
            pan=pan,
        )
    # A later file for the second person finds their own disambiguated account again.
    import_file(
        conn,
        cfg,
        chavanni(equity_row("HOME-1", pans[1], "5", "2026-04-20")),
        "second-later.csv",
        pan=pans[1],
    )
    accounts = [(a[3], a[4]) for a in active_accounts(conn)]
    assert ("HOME-1", PAN) in accounts
    assert ("HOME-1-234F", pans[1]) in accounts
    assert ("HOME-1-234F-2", pans[2]) in accounts
    assert len(accounts) == 3
    assert units(conn, HDFC, PAN) == Decimal("1")
    assert units(conn, HDFC, pans[1]) == Decimal("2") + Decimal("5")
    assert units(conn, HDFC, pans[2]) == Decimal("3")
    conn.close()


def test_zerodha_primary_rule_is_generalised_and_handles_same_last_four(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    pans = [PAN, SAME_LAST_PAN, SAME_LAST_PAN_2]
    for i, pan in enumerate(pans):
        raw = zerodha(None, ("INFY", "INE009A01021", f"2026-04-1{i}", "buy", "1", "100.00", f"T{i}"))
        prev = preview_import(conn, raw, f"tb{i}.csv")
        key = prev.unconfirmed_accounts[0].account_key
        commit_import(conn, cfg, prev, raw, pan_confirmations={key: pan})
    # Same person's next tradebook finds the same ZERODHA-1234 account.
    raw = zerodha(None, ("INFY", "INE009A01021", "2026-04-20", "buy", "2", "100.00", "T20"))
    prev = preview_import(conn, raw, "tb-later.csv")
    key = prev.unconfirmed_accounts[0].account_key
    commit_import(conn, cfg, prev, raw, pan_confirmations={key: pans[1]})
    accounts = [(a[3], a[4]) for a in active_accounts(conn)]
    assert ("ZERODHA-PRIMARY", pans[0]) in accounts
    assert ("ZERODHA-234F", pans[1]) in accounts
    assert ("ZERODHA-234F-2", pans[2]) in accounts
    assert len(accounts) == 3
    conn.close()


# --------------------------------------------------------------------------------------
# EPF and PPF accounts from a Chavanni CSV
# --------------------------------------------------------------------------------------


def test_epf_and_ppf_same_name_get_their_own_account_for_each_person(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    for pan, amount in ((PAN, "1000"), (OTHER_PAN, "2000")):
        raw = chavanni(
            ("PPF-SBI", pan, "ppf", "", "", "Public Provident Fund", "CONTRIBUTION", "2026-04-05", "1", "1", amount, "0"),
            ("EPF-EPFO", pan, "epf", "", "", "Employees Provident Fund", "CONTRIBUTION", "2026-04-06", "1", "1", amount, "0"),
        )
        import_file(conn, cfg, raw, f"{pan}.csv", pan=pan)

    accs = active_accounts(conn)
    ppf = [a for a in accs if a[3].startswith("PPF-SBI")]
    epf = [a for a in accs if a[3].startswith("EPF-EPFO")]
    assert len(ppf) == 2 and len(epf) == 2
    assert {a[4] for a in ppf} == {PAN, OTHER_PAN}
    assert {a[4] for a in epf} == {PAN, OTHER_PAN}
    for pan, amount in ((PAN, "1000"), (OTHER_PAN, "2000")):
        for prefix in ("PPF-SBI", "EPF-EPFO"):
            client = conn.execute(
                "SELECT a.external_id, a.owner_pan, le.amount FROM ledger_events le "
                "JOIN accounts a ON a.id = le.account_id "
                "WHERE a.status = 'active' AND a.external_id LIKE ? AND a.owner_pan = ? "
                "AND le.event_type != 'REVERSAL'",
                (f"{prefix}%", pan),
            ).fetchall()
            assert len(client) == 1
            assert client[0]["amount"] == amount
    conn.close()


# --------------------------------------------------------------------------------------
# Joint accounts keep working as before
# --------------------------------------------------------------------------------------


def test_joint_cas_with_second_holder_pan_is_still_a_secondary_copy(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    first = _demat_cas(
        "2026-04-30",
        owners=[DematOwner(name="Aarav Sharma", PAN=PAN)],
        shares=10,
    )
    raw1 = b"%PDF-1.4 joint-first"
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=first):
        import_file(conn, cfg, raw1, "first.pdf", pan=PAN)
    acc_id = active_accounts(conn)[0][0]
    units_before = units(conn, HDFC, PAN)

    joint = _demat_cas(
        "2026-04-30",
        owners=[
            DematOwner(name="Meera Sharma", PAN=OTHER_PAN),
            DematOwner(name="Aarav Sharma", PAN=PAN),
        ],
        shares=10,
    )
    raw2 = b"%PDF-1.4 joint-second"
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=joint):
        prev = preview_import(conn, raw2, "joint.pdf")
        assert prev.unconfirmed_accounts[0].is_secondary_joint_copy is True
        assert prev.new_count == 0
        assert prev.duplicate_count == 1
        commit_import(conn, cfg, prev, raw2)
    assert active_accounts(conn)[0][0] == acc_id
    assert len(active_accounts(conn)) == 1
    assert units(conn, HDFC, PAN) == units_before
    assert units(conn, HDFC, OTHER_PAN) == Decimal("0")
    conn.close()


def test_joint_cdsl_file_with_second_holder_pan_uses_the_joint_account(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    joint = _demat_cas(
        "2026-04-30",
        owners=[
            DematOwner(name="Aarav Sharma", PAN=PAN),
            DematOwner(name="Meera Sharma", PAN=OTHER_PAN),
        ],
        shares=10,
    )
    raw_cas = b"%PDF-1.4 joint-cdsl"
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=joint):
        import_file(conn, cfg, raw_cas, "joint.pdf", pan=PAN)
    accounts_before = active_accounts(conn)
    assert len(accounts_before) == 1
    acc_id = accounts_before[0][0]

    dpc9 = _dpc9("1208160012345678", OTHER_PAN, 5)
    prev = preview_import(conn, dpc9, "joint.dpc9")
    assert prev.unconfirmed_accounts[0].is_secondary_joint_copy is False
    answers = {g.group_key: "add" for g in prev.depository_groups if g.needs_answer}
    commit_import(conn, cfg, prev, dpc9, depository_answers=answers or None)
    assert [a[0] for a in active_accounts(conn)] == [acc_id]
    assert active_accounts(conn)[0][4] == PAN
    assert units(conn, HDFC, PAN) == Decimal("15")
    assert units(conn, HDFC, OTHER_PAN) == Decimal("0")
    conn.close()


# --------------------------------------------------------------------------------------
# Real account numbers: single holder another PAN is refused in preview and commit
# --------------------------------------------------------------------------------------


def _folio_file(day: str, qty: int, pan: str) -> tuple[bytes, CASData]:
    raw = f"%PDF-1.4 folio-{pan}-{day}-{qty}".encode()
    return raw, _summary_cas(day, "12345678/90", qty, pan=pan)


def _demat_file(day: str, qty: int, pan: str) -> tuple[bytes, NSDLCASData]:
    raw = f"%PDF-1.4 demat-{pan}-{day}-{qty}".encode()
    model = _demat_cas(
        day,
        bo_id="1208160012345678",
        owners=[DematOwner(name="Aarav Sharma" if pan == PAN else "Meera Sharma", PAN=pan)],
        shares=qty,
    )
    return raw, model


@pytest.mark.parametrize("kind", ["folio", "demat"])
def test_single_holder_real_account_number_under_another_pan_is_refused(
    tmp_path: Path, kind: str
) -> None:
    cfg, conn = setup(tmp_path)
    maker = _folio_file if kind == "folio" else _demat_file
    raw_a, model_a = maker("2026-04-30", 10, PAN)
    raw_b, model_b = maker("2026-05-31", 4, OTHER_PAN)
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model_a):
        import_file(conn, cfg, raw_a, "a.pdf", pan=PAN)
    before = counts(conn)
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model_b):
        prev_b = preview_import(conn, raw_b, "b.pdf")
        number = "12345678/90" if kind == "folio" else "1208160012345678"
        expected = (
            f"Account {'PPFAS Mutual Fund' if kind == 'folio' else 'CDSL'} · {number} "
            f"belongs to PAN ******234F, but the file names PAN ******111Q."
        )
        assert any(expected in w for w in prev_b.warnings), prev_b.warnings
        assert all(PAN not in w and OTHER_PAN not in w for w in prev_b.warnings)
        # The preview shows the present owner so the person can choose it; committing the
        # wrong PAN is refused and writes nothing.
        assert prev_b.unconfirmed_accounts[0].existing_pan == PAN
        with pytest.raises(IngestionError) as exc:
            commit_import(conn, cfg, prev_b, raw_b)
        assert expected in str(exc.value)
        assert (
            "You can change the account's owner in Settings, or choose the right file."
        ) in str(exc.value)
        assert PAN not in str(exc.value) and OTHER_PAN not in str(exc.value)
        with pytest.raises(IngestionError) as exc2:
            preview_import(
                conn,
                raw_b,
                "b.pdf",
                pan_confirmations={prev_b.unconfirmed_accounts[0].account_key: OTHER_PAN},
            )
        assert expected in str(exc2.value)
        # At the API edge the preview shows the warning and lets the present owner be chosen.
        with client_for(cfg, conn) as client:
            r = client.post(
                "/api/imports/preview",
                files={"file": ("b.pdf", raw_b, "application/pdf")},
                headers=ORIGIN,
            )
            assert r.status_code == 200, r.text
            assert "belongs to PAN ******234F" in r.text
    assert counts(conn) == before
    isin = HDFC if kind == "demat" else "INF879O01027"
    assert units(conn, isin, PAN) == Decimal("10")
    assert units(conn, isin, OTHER_PAN) == Decimal("0")
    conn.close()


@pytest.mark.parametrize("kind", ["folio", "demat"])
def test_single_holder_real_account_number_refused_at_commit_when_it_appeared_after_preview(
    tmp_path: Path, kind: str
) -> None:
    cfg, conn = setup(tmp_path)
    maker = _folio_file if kind == "folio" else _demat_file
    raw_a, model_a = maker("2026-04-30", 10, PAN)
    raw_b, model_b = maker("2026-05-31", 4, OTHER_PAN)
    # Preview B while no one owns the real number yet.
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model_b):
        prev_b = preview_import(conn, raw_b, "b.pdf")
    # Then A's file arrives and claims the number for Asha.
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model_a):
        import_file(conn, cfg, raw_a, "a.pdf", pan=PAN)
    before = counts(conn)
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model_b):
        with pytest.raises(IngestionError) as exc:
            commit_import(conn, cfg, prev_b, raw_b, pan_confirmations={prev_b.unconfirmed_accounts[0].account_key: OTHER_PAN})
    assert "belongs to PAN ******234F, but the file names PAN ******111Q." in str(exc.value)
    assert counts(conn) == before
    isin = HDFC if kind == "demat" else "INF879O01027"
    assert units(conn, isin, PAN) == Decimal("10")
    assert units(conn, isin, OTHER_PAN) == Decimal("0")
    conn.close()


# --------------------------------------------------------------------------------------
# Archive export and import
# --------------------------------------------------------------------------------------


def test_archive_export_and_import_keeps_both_same_named_accounts(tmp_path: Path) -> None:
    src, src_conn = setup(tmp_path / "src")
    import_file(
        src_conn, src, chavanni(equity_row("HOME-1", PAN, "10", "2026-04-10")), "a.csv", pan=PAN
    )
    import_file(
        src_conn,
        src,
        chavanni(equity_row("HOME-1", OTHER_PAN, "4", "2026-04-11")),
        "b.csv",
        pan=OTHER_PAN,
    )
    src_accounts = active_accounts(src_conn)
    src_units = (
        units(src_conn, HDFC, PAN),
        units(src_conn, HDFC, OTHER_PAN),
    )
    archive = export_ledger_archive(src_conn)
    src_conn.close()

    dst, dst_conn = setup(tmp_path / "dst")
    try:
        prev = preview_import(dst_conn, archive, "chavanni_ledger.zip")
        res = commit_import(dst_conn, dst, prev, archive)
        assert res.inserted_events == 2
        assert active_accounts(dst_conn) == src_accounts
        assert (units(dst_conn, HDFC, PAN), units(dst_conn, HDFC, OTHER_PAN)) == src_units
    finally:
        dst_conn.close()


# --------------------------------------------------------------------------------------
# Random: import, undo and reimport with a few people and account names
# --------------------------------------------------------------------------------------


def test_random_imports_and_undos_add_up_per_person(tmp_path: Path) -> None:
    rng = random.Random(150)
    pans = [PAN, SAME_LAST_PAN, SAME_LAST_PAN_2]
    account_names = ["HOME-1", "PPF-SBI", "ZERODHA"]
    for seq in range(3):
        cfg, conn = setup(tmp_path / f"seq{seq}")
        files = []
        for i in range(8):
            pan = rng.choice(pans)
            account = rng.choice(account_names)
            qty = Decimal(str(rng.randint(1, 9)))
            day = f"2026-{i + 1:02d}-10"
            raw = chavanni(equity_row(account, pan, str(qty), day))
            files.append((raw, f"f{i}.csv", pan, account, qty))
        active: dict[int, int] = {}  # file index -> import_file_id
        undone: dict[int, int] = {}  # file index -> import_file_id (still in DB)
        order = list(range(len(files)))
        rng.shuffle(order)
        next_file = 0
        for _ in range(18):
            choices = []
            if next_file < len(order):
                choices.append("import")
            if active:
                choices.append("undo")
            if undone:
                choices.append("reimport")
            if not choices:
                break
            action = rng.choice(choices)
            if action == "import":
                idx = order[next_file]
                next_file += 1
                raw, name, pan, _, _ = files[idx]
                _, res = import_file(conn, cfg, raw, name, pan=pan)
                active[idx] = res.import_file_id
            elif action == "undo":
                idx = rng.choice(sorted(active))
                reverse_import(conn, active.pop(idx))
                undone[idx] = max(
                    int(r["id"]) for r in conn.execute("SELECT id FROM import_files")
                )
            else:
                idx = rng.choice(sorted(undone))
                undone.pop(idx)
                raw, name, pan, _, _ = files[idx]
                _, res = import_file(conn, cfg, raw, name, pan=pan)
                active[idx] = res.import_file_id
            for pan in pans:
                expected = sum((files[i][4] for i in active if files[i][2] == pan), Decimal("0"))
                assert units(conn, HDFC, pan) == expected
        conn.close()




def _combine(*rows: tuple[str, ...]) -> bytes:
    return CHAVANNI_HEADER.encode() + b"".join(
        (",".join(str(x) for x in row) + "\n").encode() for row in rows
    )


def test_one_csv_with_two_peoples_pans_gives_each_their_own(
    tmp_path: Path, order: tuple[int, int]
) -> None:
    """Review A finding 1 / Review B blocking: one family CSV, both PANs."""
    cfg, conn = setup(tmp_path)
    rows = [
        equity_row("HOME-1", PAN, "10", "2026-04-10"),
        equity_row("HOME-1", OTHER_PAN, "4", "2026-04-11"),
    ]
    raw = _combine(rows[order[0]], rows[order[1]])
    import_file(conn, cfg, raw, "family.csv")
    assert units(conn, HDFC, PAN) == Decimal("10")
    assert units(conn, HDFC, OTHER_PAN) == Decimal("4")
    accs = active_accounts(conn)
    assert {a[4] for a in accs} == {PAN, OTHER_PAN}
    assert len(accs) == 2
    conn.close()


def test_family_csv_after_both_have_accounts_adds_to_each(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    import_file(conn, cfg, chavanni(equity_row("HOME-1", PAN, "10", "2026-04-10")), "a.csv", pan=PAN)
    import_file(conn, cfg, chavanni(equity_row("HOME-1", OTHER_PAN, "4", "2026-04-11")), "b.csv", pan=OTHER_PAN)
    first = _combine(
        equity_row("HOME-1", PAN, "1", "2026-05-10"),
        equity_row("HOME-1", OTHER_PAN, "2", "2026-05-11"),
    )
    import_file(conn, cfg, first, "family1.csv")
    assert units(conn, HDFC, PAN) == Decimal("11")
    assert units(conn, HDFC, OTHER_PAN) == Decimal("6")
    second = _combine(
        equity_row("HOME-1", OTHER_PAN, "2", "2026-06-11"),
        equity_row("HOME-1", PAN, "1", "2026-06-10"),
    )
    import_file(conn, cfg, second, "family2.csv")
    assert units(conn, HDFC, PAN) == Decimal("12")
    assert units(conn, HDFC, OTHER_PAN) == Decimal("8")
    assert len(active_accounts(conn)) == 2
    conn.close()


def test_one_csv_ppf_and_blank_account_two_people(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = _combine(
        ("PPF-SBI", PAN, "ppf", "", "", "Public Provident Fund", "CONTRIBUTION", "2026-04-05", "1", "1", "10", "0"),
        ("PPF-SBI", OTHER_PAN, "ppf", "", "", "Public Provident Fund", "CONTRIBUTION", "2026-04-06", "1", "1", "4", "0"),
    )
    import_file(conn, cfg, raw, "family-ppf.csv")
    amounts = {
        r["owner_pan"]: r["total"]
        for r in conn.execute(
            "SELECT a.owner_pan, SUM(CAST(le.amount AS REAL)) AS total FROM ledger_events le "
            "JOIN accounts a ON a.id = le.account_id WHERE le.event_type != 'REVERSAL' GROUP BY a.owner_pan"
        )
    }
    assert amounts == {PAN: 10.0, OTHER_PAN: 4.0}

    # Blank account name, two PANs with the same last four characters.
    blank_raw = _combine(
        ("", SAME_LAST_PAN, "equity", HDFC, "HDFCBANK", "HDFC Bank Ltd", "BUY", "2026-04-10", "10", "100", "1000", "0"),
        ("", SAME_LAST_PAN_2, "equity", HDFC, "HDFCBANK", "HDFC Bank Ltd", "BUY", "2026-04-11", "4", "100", "400", "0"),
    )
    import_file(conn, cfg, blank_raw, "blank-name.csv")
    assert units(conn, HDFC, SAME_LAST_PAN) == Decimal("10")
    assert units(conn, HDFC, SAME_LAST_PAN_2) == Decimal("4")
    conn.close()


@pytest.mark.parametrize("blank_first", [False, True])
def test_blank_pan_row_belongs_to_the_one_pan_of_that_account_name(
    tmp_path: Path, blank_first: bool
) -> None:
    cfg, conn = setup(tmp_path)
    explicit = equity_row("HOME-1", PAN, "10", "2026-04-10")
    blank = equity_row("HOME-1", "", "4", "2026-04-11")
    raw = _combine(blank, explicit) if blank_first else _combine(explicit, blank)
    import_file(conn, cfg, raw, "mixed.csv")
    assert units(conn, HDFC, PAN) == Decimal("14")
    assert units(conn, HDFC, OTHER_PAN) == Decimal("0")
    conn.close()


def test_blank_pan_row_with_two_pans_for_the_same_account_is_refused_naming_the_row(
    tmp_path: Path,
) -> None:
    cfg, conn = setup(tmp_path)
    raw = _combine(
        equity_row("HOME-1", PAN, "10", "2026-04-10"),
        equity_row("HOME-1", "", "4", "2026-04-11"),
        equity_row("HOME-1", OTHER_PAN, "3", "2026-04-12"),
    )
    with pytest.raises(IngestionError) as exc:
        preview_import(conn, raw, "ambiguous.csv")
    msg = str(exc.value)
    assert "line 3" in msg and "more than one PAN" in msg
    conn.close()



def test_soa_mf_placeholder_gives_each_person_an_account(tmp_path: Path) -> None:
    """Review A finding 2 / Review B note 3: SOA-MF is a made-up name, not a real number."""
    cfg, conn = setup(tmp_path)
    raw_a = b"%PDF-1.4 soa-a"
    raw_b = b"%PDF-1.4 soa-b"
    model_a = _mf_pseudo_cas(
        "2026-04-30", None, 10, pan=PAN, isin="INF879O01027", demat_bo="1208160012345678"
    )
    model_b = _mf_pseudo_cas(
        "2026-05-31", None, 4, pan=OTHER_PAN, isin="INF879O01027", demat_bo="1208160012344321"
    )
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model_a):
        import_file(conn, cfg, raw_a, "a-cdsl.pdf", pan=PAN)
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model_b):
        prev_b = preview_import(conn, raw_b, "b-cdsl.pdf")
        assert not any("SOA-MF belongs" in w for w in prev_b.warnings)
        commit_import(
            conn, cfg, prev_b, raw_b,
            pan_confirmations={u.account_key: OTHER_PAN for u in prev_b.unconfirmed_accounts},
            depository_answers={g.group_key: "add" for g in prev_b.depository_groups if g.needs_answer} or None,
        )
    assert units(conn, HDFC, PAN) == Decimal("10")
    assert units(conn, HDFC, OTHER_PAN) == Decimal("10")
    assert units(conn, "INF879O01027", PAN) == Decimal("10")
    assert units(conn, "INF879O01027", OTHER_PAN) == Decimal("4")
    accounts = active_accounts(conn)
    assert any(a[3] == "SOA-MF" and a[4] == PAN for a in accounts)
    assert any(a[3] == "SOA-MF-111Q" and a[4] == OTHER_PAN for a in accounts)
    assert len([a for a in accounts if a[3].startswith("SOA-MF")]) == 2
    conn.close()


def test_joint_demat_number_in_csv_uses_existing_joint_account(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    joint = _demat_cas(
        "2026-04-30",
        bo_id="1208160012345678",
        owners=[
            DematOwner(name="Aarav Sharma", PAN=PAN),
            DematOwner(name="Meera Sharma", PAN=OTHER_PAN),
        ],
        shares=10,
    )
    raw_cas = b"%PDF-1.4 joint-cd"
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=joint):
        import_file(conn, cfg, raw_cas, "joint.pdf", pan=PAN)
    before = active_accounts(conn)
    header = (
        "account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees,institution\n"
    )
    csv_raw = (
        header
        + f"1208160012345678,{OTHER_PAN},equity,{HDFC},HDFCBANK,HDFC Bank Ltd,BUY,2026-04-30,10,1780,17800,0,CDSL\n"
    ).encode()
    import_file(conn, cfg, csv_raw, "joint.csv")
    assert active_accounts(conn) == before
    # No second account for the joint number, whatever rows were kept or added.
    assert len(active_accounts(conn)) == 1
    assert active_accounts(conn)[0][4] == PAN
    conn.close()


def test_single_demat_number_in_csv_for_another_person_is_refused(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    cas = _demat_cas(
        "2026-04-30",
        bo_id="1208160012345678",
        owners=[DematOwner(name="Aarav Sharma", PAN=PAN)],
        shares=10,
    )
    raw_cas = b"%PDF-1.4 single-cd"
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=cas):
        import_file(conn, cfg, raw_cas, "single.pdf", pan=PAN)
    before = active_accounts(conn)
    header = (
        "account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees,institution\n"
    )
    csv_raw = (
        header
        + f"1208160012345678,{OTHER_PAN},equity,{HDFC},HDFCBANK,HDFC Bank Ltd,BUY,2026-05-02,4,100,400,0,CDSL\n"
    ).encode()
    prev = preview_import(conn, csv_raw, "single.csv")
    assert any("belongs to PAN ******234F" in w for w in prev.warnings)
    with pytest.raises(IngestionError) as exc:
        commit_import(conn, cfg, prev, csv_raw)
    assert "belongs to PAN ******234F" in str(exc.value)
    assert active_accounts(conn) == before
    conn.close()


def _reassign_account(conn, account_id: int, pan: str) -> None:
    with write_tx(conn):
        conn.execute(
            "INSERT OR IGNORE INTO pans (pan, label, is_primary, created_at) "
            "VALUES (?, ?, 0, '2026-01-01T00:00:00+00:00')",
            (pan, f"Member {pan[-4:]}"),
        )
        conn.execute(
            "UPDATE accounts SET owner_pan = ?, owner_confirmed_at = '2026-01-01T00:00:00+00:00' WHERE id = ?",
            (pan, account_id),
        )


def test_reread_keeps_saved_account_after_owner_corrected_in_settings(tmp_path: Path) -> None:
    """Review A finding 4 / decision 4."""
    cfg, conn = setup(tmp_path)
    raw = chavanni(equity_row("HOME-1", "", "10", "2026-04-10"))
    prev = preview_import(conn, raw, "chosen-b.csv")
    key = prev.unconfirmed_accounts[0].account_key
    commit_import(conn, cfg, prev, raw, pan_confirmations={key: OTHER_PAN})
    assert units(conn, HDFC, OTHER_PAN) == Decimal("10")
    acc_id = active_accounts(conn)[0][0]
    _reassign_account(conn, acc_id, PAN)
    assert units(conn, HDFC, PAN) == Decimal("10")
    before = active_accounts(conn)
    import_id = int(conn.execute("SELECT MAX(id) FROM import_files").fetchone()[0])
    with client_for(cfg, conn) as client:
        r = client.post(f"/api/imports/{import_id}/reread", headers=ORIGIN)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["reread"]["nothing_changes"] is True, body
        acc = body["unconfirmed_accounts"][0]
        assert acc["existing_pan"] == PAN
        assert acc["external_id"] == "HOME-1"
        done = client.post(
            "/api/imports/commit",
            json={"preview_token": body["preview_token"]},
            headers=ORIGIN,
        )
        assert done.status_code == 200, done.text
    assert active_accounts(conn) == before
    assert units(conn, HDFC, PAN) == Decimal("10")
    assert units(conn, HDFC, OTHER_PAN) == Decimal("0")
    conn.close()


def test_reread_new_pan_choice_wins_after_owner_corrected(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = chavanni(equity_row("HOME-1", "", "10", "2026-04-10"))
    prev = preview_import(conn, raw, "chosen-b.csv")
    key = prev.unconfirmed_accounts[0].account_key
    commit_import(conn, cfg, prev, raw, pan_confirmations={key: OTHER_PAN})
    acc_id = active_accounts(conn)[0][0]
    _reassign_account(conn, acc_id, PAN)
    import_id = int(conn.execute("SELECT MAX(id) FROM import_files").fetchone()[0])
    new_pan = "ZZZZZ9999Z"
    with client_for(cfg, conn) as client:
        r = client.post(
            f"/api/imports/{import_id}/reread",
            data={"pan_confirmations": json.dumps({key: new_pan})},
            headers=ORIGIN,
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["reread"]["nothing_changes"] is False
        done = client.post(
            "/api/imports/commit",
            json={
                "preview_token": body["preview_token"],
                "pan_confirmations": {u["account_key"]: new_pan for u in body["unconfirmed_accounts"]},
            },
            headers=ORIGIN,
        )
        assert done.status_code == 200, done.text
    assert units(conn, HDFC, new_pan) == Decimal("10")
    assert units(conn, HDFC, PAN) == Decimal("0")
    conn.close()


def test_reread_keeps_saved_demat_after_owner_moved(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    model = _demat_cas(
        "2026-04-30",
        bo_id="1208160012345678",
        owners=[DematOwner(name="Aarav Sharma", PAN=PAN)],
        shares=10,
    )
    raw = b"%PDF-1.4 demat-owner-change"
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model):
        import_file(conn, cfg, raw, "demat.pdf", pan=PAN)
    acc_id = active_accounts(conn)[0][0]
    _reassign_account(conn, acc_id, OTHER_PAN)
    import_id = int(conn.execute("SELECT MAX(id) FROM import_files").fetchone()[0])
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model):
        with client_for(cfg, conn) as client:
            r = client.post(f"/api/imports/{import_id}/reread", headers=ORIGIN)
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["reread"]["nothing_changes"] is True, body
            assert body["unconfirmed_accounts"][0]["existing_pan"] == OTHER_PAN
            done = client.post(
                "/api/imports/commit",
                json={"preview_token": body["preview_token"]},
                headers=ORIGIN,
            )
            assert done.status_code == 200, done.text
    assert units(conn, HDFC, OTHER_PAN) == Decimal("10")
    conn.close()


def test_owner_changed_folio_still_accepts_new_file_naming_same_old_pan(tmp_path: Path) -> None:
    """Decision 6: an earlier import named the same PAN, so the owner was changed on purpose."""
    cfg, conn = setup(tmp_path)
    raw_a, model_a = _folio_file("2026-04-30", 10, PAN)
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model_a):
        import_file(conn, cfg, raw_a, "a.pdf", pan=PAN)
    acc_id = active_accounts(conn)[0][0]
    _reassign_account(conn, acc_id, OTHER_PAN)
    raw_b, model_b = _folio_file("2026-06-30", 12, PAN)
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model_b):
        import_file(conn, cfg, raw_b, "b.pdf", pan=PAN)
    assert len(active_accounts(conn)) == 1
    assert active_accounts(conn)[0][4] == OTHER_PAN
    assert units(conn, "INF879O01027", OTHER_PAN) == Decimal("12")
    assert units(conn, "INF879O01027", PAN) == Decimal("0")
    conn.close()


def test_owner_changed_demat_still_accepts_new_file_naming_same_old_pan(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw_a, model_a = _demat_file("2026-04-30", 10, PAN)
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model_a):
        import_file(conn, cfg, raw_a, "a.pdf", pan=PAN)
    acc_id = active_accounts(conn)[0][0]
    _reassign_account(conn, acc_id, OTHER_PAN)
    raw_b, model_b = _demat_file("2026-06-30", 12, PAN)
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model_b):
        import_file(conn, cfg, raw_b, "b.pdf", pan=PAN)
    assert len(active_accounts(conn)) == 1
    assert active_accounts(conn)[0][4] == OTHER_PAN
    assert units(conn, HDFC, OTHER_PAN) == Decimal("12")
    conn.close()


def test_owner_chosen_on_first_import_counts_for_later_real_file(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw_a, model_a = _folio_file("2026-04-30", 10, PAN)
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model_a):
        prev = preview_import(conn, raw_a, "a.pdf")
        key = prev.unconfirmed_accounts[0].account_key
        commit_import(conn, cfg, prev, raw_a, pan_confirmations={key: OTHER_PAN})
    assert active_accounts(conn)[0][4] == OTHER_PAN
    raw_b, model_b = _folio_file("2026-06-30", 12, PAN)
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model_b):
        import_file(conn, cfg, raw_b, "b.pdf", pan=PAN)
    assert len(active_accounts(conn)) == 1
    assert units(conn, "INF879O01027", OTHER_PAN) == Decimal("12")
    conn.close()


def test_real_number_refused_without_earlier_import_but_present_owner_can_be_chosen(
    tmp_path: Path,
) -> None:
    cfg, conn = setup(tmp_path)
    raw_a, model_a = _folio_file("2026-04-30", 10, PAN)
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model_a):
        import_file(conn, cfg, raw_a, "a.pdf", pan=PAN)
    acc_id = active_accounts(conn)[0][0]
    _reassign_account(conn, acc_id, OTHER_PAN)
    # Undo removes the only import that named the old PAN; the account stays with its new owner.
    reverse_import(conn, 1)
    raw_b, model_b = _folio_file("2026-06-30", 12, PAN)
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model_b):
        prev = preview_import(conn, raw_b, "b.pdf")
        key = prev.unconfirmed_accounts[0].account_key
        assert any("belongs to PAN ******111Q" in w for w in prev.warnings)
        with pytest.raises(IngestionError):
            commit_import(conn, cfg, prev, raw_b)
        # Choosing the present owner's PAN lets the correct file in to that account.
        chosen_prev = preview_import(
            conn, raw_b, "b.pdf", pan_confirmations={key: OTHER_PAN}
        )
        commit_import(
            conn, cfg, chosen_prev, raw_b, pan_confirmations={key: OTHER_PAN}
        )
    assert len(active_accounts(conn)) == 1
    assert active_accounts(conn)[0][4] == OTHER_PAN
    assert units(conn, "INF879O01027", OTHER_PAN) == Decimal("12")
    conn.close()


def test_same_folio_number_at_two_fund_houses_is_two_accounts(tmp_path: Path) -> None:
    """Decision 7 / Review B note 2."""
    cfg, conn = setup(tmp_path)
    raw_a, model_a = _folio_file("2026-04-30", 10, PAN)
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model_a):
        import_file(conn, cfg, raw_a, "a.pdf", pan=PAN)
    raw_b = b"%PDF-1.4 folio-other-house"
    model_b = _mf_pseudo_cas(
        "2026-05-31", "12345678/90", 4, pan=OTHER_PAN, isin="INF179K01XQ0",
        amfi="119551", name="Other House Fund - Direct Growth",
    )
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model_b):
        prev_b = preview_import(conn, raw_b, "b.pdf")
        assert not any("belongs to PAN" in w for w in prev_b.warnings)
        commit_import(
            conn, cfg, prev_b, raw_b,
            pan_confirmations={u.account_key: OTHER_PAN for u in prev_b.unconfirmed_accounts},
        )
    assert units(conn, "INF879O01027", PAN) == Decimal("10")
    assert units(conn, "INF179K01XQ0", OTHER_PAN) == Decimal("4")
    # A later file for the second person finds their own account again.
    raw_b2 = b"%PDF-1.4 folio-other-house-2"
    model_b2 = _mf_pseudo_cas(
        "2026-06-30", "12345678/90", 6, pan=OTHER_PAN, isin="INF179K01XQ0",
        amfi="119551", name="Other House Fund - Direct Growth",
    )
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model_b2):
        import_file(conn, cfg, raw_b2, "b2.pdf", pan=OTHER_PAN)
    assert units(conn, "INF179K01XQ0", OTHER_PAN) == Decimal("6")
    assert len([a for a in active_accounts(conn) if a[1] == "mf_folio"]) == 2
    conn.close()


def test_same_folio_number_at_two_houses_same_issuer_keeps_ordinary_refusal(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw_a, model_a = _folio_file("2026-04-30", 10, PAN)
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model_a):
        import_file(conn, cfg, raw_a, "a.pdf", pan=PAN)
    raw_b = b"%PDF-1.4 folio-same-house"
    model_b = _mf_pseudo_cas(
        "2026-05-31", "12345678/90", 4, pan=OTHER_PAN, isin="INF879O01099",
        amfi="119552", name="Same House Fund - Direct Growth",
    )
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model_b):
        prev_b = preview_import(conn, raw_b, "b.pdf")
        assert any("belongs to PAN ******234F" in w for w in prev_b.warnings)
        with pytest.raises(IngestionError):
            commit_import(conn, cfg, prev_b, raw_b)
    assert len(active_accounts(conn)) == 1
    conn.close()



def test_reread_keeps_saved_folio_after_owner_moved(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw, model = _folio_file("2026-04-30", 10, PAN)
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model):
        import_file(conn, cfg, raw, "folio.pdf", pan=PAN)
    acc_id = active_accounts(conn)[0][0]
    _reassign_account(conn, acc_id, OTHER_PAN)
    import_id = int(conn.execute("SELECT MAX(id) FROM import_files").fetchone()[0])
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model):
        with client_for(cfg, conn) as client:
            r = client.post(f"/api/imports/{import_id}/reread", headers=ORIGIN)
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["reread"]["nothing_changes"] is True, body
            assert body["unconfirmed_accounts"][0]["existing_pan"] == OTHER_PAN
            done = client.post(
                "/api/imports/commit",
                json={"preview_token": body["preview_token"]},
                headers=ORIGIN,
            )
            assert done.status_code == 200, done.text
    assert units(conn, "INF879O01027", OTHER_PAN) == Decimal("10")
    assert units(conn, "INF879O01027", PAN) == Decimal("0")
    conn.close()


def test_random_mixed_family_csvs_no_pan_rereads_joint_and_two_houses(tmp_path: Path) -> None:
    rng = random.Random(152)
    pans = [PAN, SAME_LAST_PAN, SAME_LAST_PAN_2]
    for seq in range(2):
        cfg, conn = setup(tmp_path / f"mixed{seq}")
        # A joint demat number and the same folio number at two fund houses.
        joint_model = _demat_cas(
            "2026-01-31",
            bo_id="1208160012345678",
            owners=[
                DematOwner(name="Aarav Sharma", PAN=PAN),
                DematOwner(name="Meera Sharma", PAN=SAME_LAST_PAN),
            ],
            shares=10,
        )
        import_file(
            conn, cfg, f"%PDF-1.4 mixed-joint-{seq}".encode(), "joint.pdf",
            pan=PAN, cas_model=joint_model,
        )
        house1_model = _summary_cas("2026-02-28", "12345678/90", 10, pan=PAN)
        import_file(
            conn, cfg, f"%PDF-1.4 mixed-h1-{seq}".encode(), "house1.pdf",
            pan=PAN, cas_model=house1_model,
        )
        house2_model = _mf_pseudo_cas(
            "2026-02-28", "12345678/90", 4, pan=SAME_LAST_PAN,
            isin="INF179K01XQ0", amfi="119551", name="Other House Fund",
        )
        import_file(
            conn, cfg, f"%PDF-1.4 mixed-h2-{seq}".encode(), "house2.pdf",
            pan=SAME_LAST_PAN, cas_model=house2_model,
        )
        baseline_units = {pan: Decimal("0") for pan in pans}
        baseline_units[PAN] += Decimal("10")  # joint demat account belongs to first holder

        files = []
        # Two people, one family CSV, same account name.
        family_pans = (pans[seq % 3], pans[(seq + 2) % 3])
        q1 = Decimal(str(rng.randint(1, 5)))
        q2 = Decimal(str(rng.randint(1, 5)))
        files.append(
            {
                "raw": _combine(
                    equity_row("HOME-1", family_pans[0], str(q1), "2026-03-10"),
                    equity_row("HOME-1", family_pans[1], str(q2), "2026-03-11"),
                ),
                "name": "family.csv",
                "pan": None,
                "rows": {family_pans[0]: q1, family_pans[1]: q2},
            }
        )
        # A file without a PAN, confirmed by the person.
        nop_pan = rng.choice(pans)
        nop_qty = Decimal(str(rng.randint(1, 5)))
        files.append(
            {
                "raw": chavanni(
                    equity_row("NOPAN-MIXED", "", str(nop_qty), "2026-04-10")
                ),
                "name": "nopan.csv",
                "pan": nop_pan,
                "account": "NOPAN-MIXED",
                "rows": {nop_pan: nop_qty},
            }
        )
        # A joint demat number in a Chavanni CSV (second holder) goes into the joint account.
        header = (
            "account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees,institution\n"
        )
        joint_qty = Decimal("3")
        files.append(
            {
                "raw": (
                    header
                    + f"1208160012345678,{SAME_LAST_PAN},equity,{HDFC},HDFCBANK,HDFC Bank Ltd,"
                    "BUY,2026-09-10,3,100,300,0,CDSL\n"
                ).encode(),
                "name": "joint.csv",
                "pan": SAME_LAST_PAN,
                "rows": {PAN: joint_qty},
            }
        )

        for f in files:
            raw, name = f["raw"], f["name"]
            prev = preview_import(conn, raw, name)
            if f["pan"]:
                f["confirmations"] = {
                    u.account_key: f["pan"] for u in prev.unconfirmed_accounts
                }
            else:
                f["confirmations"] = {}

        active: dict[int, int] = {}
        undone: dict[int, int] = {}
        order = list(range(len(files)))
        rng.shuffle(order)
        expected = dict(baseline_units)
        for step in range(8):
            choices = []
            if order:
                choices.append("import")
            if active:
                choices.append("undo")
            if undone:
                choices.append("reimport")
            action = rng.choice(choices)
            if action == "import":
                idx = order.pop(0)
                f = files[idx]
                with patch(
                    "chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf"
                ):
                    _, res = import_file(
                        conn, cfg, f["raw"], f["name"], pan=f["pan"]
                    )
                active[idx] = res.import_file_id
                for pan, qty in f["rows"].items():
                    expected[pan] += qty
            elif action == "undo":
                idx = rng.choice(sorted(active))
                reverse_import(conn, active.pop(idx))
                undone[idx] = True
                for pan, qty in files[idx]["rows"].items():
                    expected[pan] -= qty
            else:
                idx = rng.choice(sorted(undone))
                undone.pop(idx)
                f = files[idx]
                _, res = import_file(conn, cfg, f["raw"], f["name"], pan=f["pan"])
                active[idx] = res.import_file_id
                for pan, qty in f["rows"].items():
                    expected[pan] += qty
            for pan in pans:
                assert units(conn, HDFC, pan) == expected[pan], (seq, step, pan, expected)
        # Owner changes between import and re-read: the saved account stays with its rows.
        if 1 in active:
            nop = files[1]
            old_pan = nop["pan"]
            new_pan = next(p for p in pans if p != old_pan)
            acc = conn.execute(
                "SELECT id FROM accounts WHERE kind = 'demat' AND institution = 'Broker' "
                "AND external_id = 'NOPAN-MIXED' AND status = 'active'"
            ).fetchone()
            assert acc is not None
            _reassign_account(conn, int(acc["id"]), new_pan)
            expected[old_pan] -= nop["rows"][old_pan]
            expected[new_pan] += nop["rows"][old_pan]
            preview, raw, context = reread_import_preview(conn, cfg, active[1])
            assert preview.unconfirmed_accounts[0].existing_pan == new_pan
            commit_reread_import(conn, cfg, preview, raw, context)
            for pan in pans:
                assert units(conn, HDFC, pan) == expected[pan], (seq, "reread", pan, expected)
        # The two-houses folios stayed separate and the second house was not moved.
        assert units(conn, "INF879O01027", PAN) == Decimal("10")
        assert units(conn, "INF179K01XQ0", SAME_LAST_PAN) == Decimal("4")
        # The joint demat number did not create a second account for the second holder.
        assert len(
            conn.execute(
                "SELECT id FROM accounts WHERE kind = 'demat' AND institution = 'CDSL' "
                "AND external_id LIKE '1208160012345678%' AND status = 'active'"
            ).fetchall()
        ) == 1
        conn.close()


# --------------------------------------------------------------------------------------
# Fix check of 9b6784f
# --------------------------------------------------------------------------------------


def _house_cas(day: str, folio: str | None, qty: int, pan: str, isin: str) -> NSDLCASData:
    return _mf_pseudo_cas(
        day, folio, qty, pan=pan, isin=isin, amfi=isin[3:9], name=f"Made Up {isin[3:7]} Fund"
    )


@pytest.mark.parametrize("folio", [None, "12345678", "0012345/67"])
def test_three_people_with_one_folio_number_at_unnamed_different_houses(
    tmp_path: Path, folio: str | None
) -> None:
    cfg, conn = setup(tmp_path)
    people = {PAN: "INF879O01027", OTHER_PAN: "INF179K01XQ0", SAME_LAST_PAN: "INF090I01239"}
    # Every person has three statements: later files must find the same account again.
    for month, qty in ((4, 10), (5, 12), (6, 15)):
        for pan, isin in people.items():
            import_file(
                conn, cfg, f"%PDF-1.4 {month} {pan}".encode(), f"{month}-{pan}.pdf", pan=pan,
                cas_model=_house_cas(f"2026-0{month}-28", folio, qty, pan, isin),
            )
            assert units(conn, isin, pan) == qty
    assert len(active_accounts(conn)) == 3
    assert {a[4] for a in active_accounts(conn)} == set(people)
    conn.close()


def test_own_folio_at_unnamed_house_gets_the_house_of_a_later_file(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    for pan, isin, qty in ((PAN, "INF179K01XQ0", 10), (OTHER_PAN, "INF879O01027", 4)):
        import_file(
            conn, cfg, f"%PDF-1.4 {pan}".encode(), f"{pan}.pdf", pan=pan,
            cas_model=_house_cas("2026-04-30", "12345678", qty, pan, isin),
        )
    import_file(
        conn, cfg, b"%PDF-1.4 named", "named.pdf", pan=OTHER_PAN,
        cas_model=_summary_cas("2026-05-31", "12345678", 6, pan=OTHER_PAN),
    )
    assert units(conn, "INF879O01027", OTHER_PAN) == 6
    assert units(conn, "INF179K01XQ0", PAN) == 10
    folios = [(a[2], a[3], a[4]) for a in active_accounts(conn) if a[1] == "mf_folio"]
    assert len(folios) == 2 and ("PPFAS Mutual Fund", "12345678", OTHER_PAN) in folios, folios
    conn.close()


def test_moved_folio_with_a_new_fund_house_stays_one_account(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    import_file(
        conn, cfg, b"%PDF-1.4 one", "one.pdf", pan=PAN,
        cas_model=_house_cas("2026-04-30", "12345678", 10, PAN, "INF879O01027"),
    )
    _reassign_account(conn, active_accounts(conn)[0][0], OTHER_PAN)
    import_file(
        conn, cfg, b"%PDF-1.4 two", "two.pdf", pan=PAN,
        cas_model=_house_cas("2026-05-31", "12345678", 4, PAN, "INF179K01XQ0"),
    )
    assert len(active_accounts(conn)) == 1
    assert units(conn, "INF179K01XQ0", OTHER_PAN) == 4
    conn.close()


def test_api_marks_another_persons_number_so_no_owner_is_filled_in(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    import_file(conn, cfg, chavanni(equity_row("1208160012345678", PAN, "10", "2026-04-10")), "a.csv")
    raw = chavanni(equity_row("1208160012345678", OTHER_PAN, "4", "2026-04-11"))
    with client_for(cfg, conn) as client:
        r = client.post("/api/imports/preview", files={"file": ("b.csv", raw, "text/csv")}, headers=ORIGIN)
        assert r.status_code == 200, r.text
        body = r.json()
        (acc,) = body["unconfirmed_accounts"]
        assert acc["owner_conflict"] is True and acc["pan_required"] is True
        assert "belongs to PAN ******234F" in acc["pan_required_message"]
        # Nothing chosen: refused. The present owner chosen: accepted.
        commit = {"preview_token": body["preview_token"]}
        assert client.post("/api/imports/commit", json=commit, headers=ORIGIN).status_code == 400
        commit["pan_confirmations"] = {acc["account_key"]: PAN}
        done = client.post("/api/imports/commit", json=commit, headers=ORIGIN)
        assert done.status_code == 200, done.text
    assert units(conn, HDFC, PAN) == 14
    conn.close()


@pytest.mark.parametrize(
    ("first", "second", "chosen"),
    [
        (("HOME-1", PAN, "Broker"), ("HOME-1", "", ""), None),
        (("HOME-1", PAN, ""), ("HOME-1", OTHER_PAN, ""), PAN),
        (("1208160012345678", PAN, "CDSL"), ("12081600-12345678", "", "CDSL"), None),
    ],
)
def test_equal_rows_of_two_blocks_in_one_account_are_both_kept(
    tmp_path: Path, first: tuple[str, ...], second: tuple[str, ...], chosen: str | None
) -> None:
    cfg, conn = setup(tmp_path)
    raw = b"account,pan,institution,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees\n"
    for cells in (first, second):
        raw += (",".join(cells) + f",equity,{HDFC},HDFCBANK,HDFC Bank Ltd,BUY,2026-04-10,5,100,500,0\n").encode()
    prev = preview_import(conn, raw, "two.csv")
    choices = {u.account_key: chosen for u in prev.unconfirmed_accounts} if chosen else None
    done = commit_import(conn, cfg, prev, raw, pan_confirmations=choices)
    assert (done.inserted_events, done.skipped_duplicates) == (2, 0)
    assert units(conn, HDFC, PAN) == 10
    # Reading the file again finds both rows, and so does importing it after an undo.
    preview, saved, context = reread_import_preview(conn, cfg, done.import_file_id)
    assert context.nothing_changes is True
    commit_reread_import(conn, cfg, preview, saved, context)
    assert units(conn, HDFC, PAN) == 10
    conn.close()


def test_reread_of_a_joint_statement_after_an_owner_change_keeps_its_units(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    owners = [DematOwner(name="Aarav Sharma", PAN=PAN), DematOwner(name="Meera Sharma", PAN=OTHER_PAN)]
    first = _demat_cas("2026-04-30", owners=owners, shares=10)
    second = _demat_cas("2026-04-30", owners=owners[::-1], shares=10)
    _, res_a = import_file(conn, cfg, b"%PDF-1.4 a", "a.pdf", pan=PAN, cas_model=first)
    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=second):
        prev = preview_import(conn, b"%PDF-1.4 b", "b.pdf")
        assert prev.unconfirmed_accounts[0].is_secondary_joint_copy is True
        res_b = commit_import(conn, cfg, prev, b"%PDF-1.4 b")
    _reassign_account(conn, active_accounts(conn)[0][0], OTHER_PAN)
    for model, file_id in ((first, res_a.import_file_id), (second, res_b.import_file_id)):
        with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model):
            preview, raw, context = reread_import_preview(conn, cfg, file_id)
            commit_reread_import(conn, cfg, preview, raw, context)
        assert units(conn, HDFC, OTHER_PAN) == 10
        assert len(active_accounts(conn)) == 1
    conn.close()


@pytest.mark.parametrize("case", ["undo_csv", "reread_both", "undo_april", "second_holder"])
def test_joint_units_survive_the_undo_or_reread_after_an_owner_change(tmp_path: Path, case: str) -> None:
    """After a re-read of the May file, other files are undone or read again: 12 shares stay."""
    cfg, conn = setup(tmp_path)
    owners = [DematOwner(name="Aarav Sharma", PAN=PAN), DematOwner(name="Meera Sharma", PAN=OTHER_PAN)]
    may = _demat_cas("2026-05-31", owners=owners, shares=12)
    april = _demat_cas(
        "2026-04-30", owners=owners[::-1] if case == "second_holder" else owners, shares=10
    )

    def load(model: NSDLCASData, name: str) -> int:
        with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model):
            raw = f"%PDF-1.4 {name}".encode()
            return commit_import(conn, cfg, preview_import(conn, raw, name), raw).import_file_id

    def reread(model: NSDLCASData, file_id: int) -> None:
        with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", return_value=model):
            preview, raw, context = reread_import_preview(conn, cfg, file_id)
            commit_reread_import(conn, cfg, preview, raw, context)

    if case == "undo_csv":
        _, csv = import_file(
            conn, cfg, chavanni(equity_row("HOME-9", OTHER_PAN, "3", "2026-04-02")), "b.csv"
        )
        may_id = load(may, "may.pdf")
    elif case == "second_holder":
        may_id = load(may, "may.pdf")
        april_id = load(april, "april.pdf")
    else:
        april_id = load(april, "april.pdf")
        may_id = load(may, "may.pdf")
    joint = next(a[0] for a in active_accounts(conn) if a[2] == "CDSL")
    _reassign_account(conn, joint, OTHER_PAN)
    reread(may, may_id)
    if case == "undo_csv":
        reverse_import(conn, csv.import_file_id)
    elif case == "undo_april":
        reverse_import(conn, april_id)
    else:
        reread(april, april_id)
    assert units(conn, HDFC, OTHER_PAN) == 12
    # Nothing is left out either when everything is undone and read again in another order.
    reread(may, may_id)
    assert units(conn, HDFC, OTHER_PAN) == 12
    conn.close()
