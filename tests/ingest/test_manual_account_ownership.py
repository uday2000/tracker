"""Issue #153: manual entries follow the same account rule as files.

All names, PANs and statements here are made up.
"""

from __future__ import annotations

import contextlib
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
from chavanni.core.ingest.pipeline import (
    commit_import,
    preview_import,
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
FUND_ISIN = "INF879O01027"
HDFC_FUND_ISIN = "INF179K01XQ0"
ORIGIN = {"Origin": "https://localhost"}
CHAVANNI_HEADER = "account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees\n"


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


def chavanni(*rows: tuple[str, ...], header: str = CHAVANNI_HEADER) -> bytes:
    return header.encode() + b"".join(
        (",".join(str(x) for x in row) + "\n").encode() for row in rows
    )


def equity_row(
    account: str,
    pan: str,
    quantity: str,
    day: str,
    *,
    institution: str | None = None,
    kind: str = "equity",
    isin: str = HDFC,
    ticker: str = "HDFCBANK",
    name: str = "HDFC Bank Ltd",
    event_type: str = "BUY",
) -> tuple[str, ...]:
    amount = str(Decimal(quantity) * Decimal("100"))
    row = [account, pan, kind, isin, ticker, name, event_type, day, quantity, "100", amount, "0"]
    if institution is not None:
        row.append(institution)
    return tuple(row)


def csv_header(institution: bool = False) -> str:
    return CHAVANNI_HEADER.strip() + (",institution\n" if institution else "\n")


def import_file(conn, cfg, raw: bytes, name: str, *, pan: str | None = None, cas_model=None):
    ctx = (
        patch(
            "chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf",
            return_value=cas_model,
        )
        if cas_model is not None
        else contextlib.nullcontext()
    )
    with ctx:
        prev = preview_import(conn, raw, name)
        confirmations: dict[str, str] = {}
        for u in prev.unconfirmed_accounts:
            if pan:
                confirmations[u.account_key] = pan
        answers = {g.group_key: "add" for g in prev.depository_groups if g.needs_answer}
        result = commit_import(
            conn,
            cfg,
            prev,
            raw,
            pan_confirmations=confirmations,
            depository_answers=answers or None,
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


def counts(conn) -> tuple[int, int, int]:
    return (
        conn.execute("SELECT count(*) FROM accounts").fetchone()[0],
        conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0],
        conn.execute("SELECT count(*) FROM import_files").fetchone()[0],
    )


def manual(client: TestClient, **overrides: object):
    body: dict[str, object] = {
        "pan": PAN,
        "account_external_id": "HOME-1",
        "kind": "equity",
        "isin": HDFC,
        "ticker": "HDFCBANK",
        "name": "HDFC Bank Ltd",
        "event_type": "BUY",
        "trade_date": "2026-04-10",
        "quantity": "10",
        "price": "100",
        "amount": "1000.00",
        "fees": "0",
    }
    body.update(overrides)
    for key in list(body):
        if body[key] is None:
            body.pop(key)
    return client.post("/api/manual-events", json=body, headers=ORIGIN)


def _summary_cas(day: str, folio: str, units_qty: int, *, pan: str, isin: str = FUND_ISIN) -> CASData:
    close = Decimal(units_qty)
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
            nav=Decimal("88"),
            cost=Decimal(units_qty * 80),
            value=close * Decimal("88"),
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


def _demat_cas(day: str, *, bo_id: str, owners: list[DematOwner], shares: int) -> NSDLCASData:
    return NSDLCASData(
        statement_period=StatementPeriod(**{"from": "2025-01-01", "to": day}),
        investor_info=InvestorInfo(
            name="Aarav Sharma", email="a@example.com", address="Bengaluru", mobile="9999999999"
        ),
        file_type=FileType.CDSL,
        accounts=[
            DematAccount(
                name="Zerodha Broking",
                type="CDSL Demat Account",
                dp_id=bo_id[:8],
                client_id=bo_id[8:],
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
) -> NSDLCASData:
    mf = MutualFund(
        name=f"Made Up {isin[3:7]} Fund - Direct Plan - Growth",
        isin=isin,
        amfi=isin[3:9],
        type="Equity Scheme",
        balance=Decimal(units_qty),
        nav=Decimal("88"),
        value=Decimal(units_qty) * Decimal("88"),
        **({"folio": folio} if folio is not None else {}),
    )
    return NSDLCASData(
        statement_period=StatementPeriod(**{"from": "2025-01-01", "to": day}),
        investor_info=InvestorInfo(
            name="Aarav Sharma", email="a@example.com", address="Bengaluru", mobile="9999999999"
        ),
        file_type=FileType.CDSL,
        accounts=[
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
        ],
    )


# --------------------------------------------------------------------------------------
# The issue example and the same last four characters
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_manual_entry_same_account_name_gives_each_person_their_own(
    tmp_path: Path, order: tuple[int, int]
) -> None:
    cfg, conn = setup(tmp_path)
    entries = [
        ("pan-1", {"pan": PAN, "quantity": "10", "amount": "1000"}),
        ("pan-2", {"pan": OTHER_PAN, "quantity": "4", "amount": "400"}),
    ]
    with client_for(cfg, conn) as client:
        answers = []
        for idx in order:
            _, body = entries[idx]
            r = manual(client, **body)
            assert r.status_code == 200, r.text
            answers.append((idx, r.json()))
    assert units(conn, HDFC, PAN) == Decimal("10")
    assert units(conn, HDFC, OTHER_PAN) == Decimal("4")
    accs = active_accounts(conn)
    assert len(accs) == 2
    first_pan = entries[order[0]][1]["pan"]
    second_pan = entries[order[1]][1]["pan"]
    assert any(a[3] == "HOME-1" and a[4] == first_pan for a in accs)
    assert any(a[3] == f"HOME-1-{second_pan[-4:]}" and a[4] == second_pan for a in accs)
    # The answer says which account was used, including the second person's own account.
    second = next(body for idx, body in answers if idx == order[1])
    assert second["account_external_id"] == f"HOME-1-{second_pan[-4:]}"
    assert "HTTP" not in str(second.get("account_label", ""))
    assert str(second["account_label"]).endswith(f"HOME-1-{second_pan[-4:]}")
    conn.close()


def test_manual_entry_same_last_four_chars_gets_two_accounts(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    with client_for(cfg, conn) as client:
        r1 = manual(client, pan=PAN, quantity="10", amount="1000")
        r2 = manual(client, pan=SAME_LAST_PAN, quantity="4", amount="400")
        assert r1.status_code == 200, r1.text
        assert r2.status_code == 200, r2.text
        b1, b2 = r1.json(), r2.json()
    assert b1["account_id"] != b2["account_id"]
    assert b1["account_external_id"] != b2["account_external_id"]
    assert b2["account_external_id"] == "HOME-1-234F"
    assert units(conn, HDFC, PAN) == Decimal("10")
    assert units(conn, HDFC, SAME_LAST_PAN) == Decimal("4")
    assert len(active_accounts(conn)) == 2
    owners = {a[4] for a in active_accounts(conn)}
    assert owners == {PAN, SAME_LAST_PAN}
    conn.close()


def test_manual_entry_without_account_name_default_is_per_person(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    with client_for(cfg, conn) as client:
        r1 = manual(client, pan=PAN, account_external_id=None, quantity="10", amount="1000")
        r2 = manual(
            client, pan=SAME_LAST_PAN, account_external_id=None, quantity="4", amount="400"
        )
        assert r1.status_code == 200, r1.text
        assert r2.status_code == 200, r2.text
        b1, b2 = r1.json(), r2.json()
    assert b1["account_id"] != b2["account_id"]
    assert b1["account_external_id"] == "MANUAL-234F"
    assert b2["account_external_id"] != b1["account_external_id"]
    assert units(conn, HDFC, PAN) == Decimal("10")
    assert units(conn, HDFC, SAME_LAST_PAN) == Decimal("4")
    assert len(active_accounts(conn)) == 2
    conn.close()


# --------------------------------------------------------------------------------------
# Every kind of manual entry
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "extra"),
    [
        ("equity", {"event_type": "BUY", "quantity": "10", "amount": "1000"}),
        ("etf", {"event_type": "BUY", "isin": "INF204KB17I5", "ticker": "GOLDBEES", "name": "Gold ETF", "quantity": "10", "amount": "1000"}),
        ("mutual_fund", {"event_type": "BUY", "isin": FUND_ISIN, "ticker": "PPFAS", "name": "Made Up Fund", "quantity": "10", "amount": "1000"}),
        ("sgb", {"event_type": "SGB_ISSUE", "isin": "IN0020200195", "ticker": "SGBSEP28VI", "name": "Sovereign Gold Bond", "quantity": "10", "price": "5000", "amount": "50000"}),
        ("epf", {"event_type": "CONTRIBUTION", "ticker": "", "isin": None, "name": "Employees Provident Fund", "quantity": "1", "price": "1", "amount": "1000"}),
        ("ppf", {"event_type": "CONTRIBUTION", "ticker": "", "isin": None, "name": "Public Provident Fund", "quantity": "1", "price": "1", "amount": "1000"}),
        ("custom", {"event_type": "BUY", "ticker": "", "isin": None, "name": "Made Up Bond", "quantity": "10", "amount": "1000"}),
    ],
)
def test_each_manual_kind_uses_resolve_account(tmp_path: Path, kind: str, extra: dict) -> None:
    cfg, conn = setup(tmp_path)
    with client_for(cfg, conn) as client:
        base = {"kind": kind, **extra}
        r1 = manual(client, **{**base, "pan": PAN, "quantity": extra["quantity"], "amount": extra["amount"]})
        assert r1.status_code == 200, r1.text
        r2 = manual(
            client,
            **{
                **base,
                "pan": OTHER_PAN,
                "quantity": "4" if extra["quantity"] != "1" else "1",
                "amount": str(Decimal(extra["amount"]) * Decimal("0.4")),
            },
        )
        assert r2.status_code == 200, r2.text
        b1, b2 = r1.json(), r2.json()
    assert b1["account_id"] != b2["account_id"]
    assert b2["account_external_id"] == f"HOME-1-{OTHER_PAN[-4:]}"
    owners = {a[4] for a in active_accounts(conn)}
    assert owners == {PAN, OTHER_PAN}
    # Each person's rows sit on their own account.
    for pan, account_id in ((PAN, b1["account_id"]), (OTHER_PAN, b2["account_id"])):
        rows = conn.execute(
            "SELECT le.account_id FROM ledger_events le JOIN accounts a ON a.id = le.account_id "
            "WHERE le.event_type != 'REVERSAL' AND a.owner_pan = ?",
            (pan,),
        ).fetchall()
        assert rows and {int(r[0]) for r in rows} == {int(account_id)}
    conn.close()



def test_manual_entry_of_joint_holder_goes_into_joint_account(tmp_path: Path) -> None:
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
    raw = b"%PDF-1.4 joint-manual"
    import_file(conn, cfg, raw, "joint.pdf", pan=PAN, cas_model=joint)
    before = active_accounts(conn)
    assert len(before) == 1
    with client_for(cfg, conn) as client:
        r = manual(
            client,
            pan=OTHER_PAN,
            account_institution="CDSL",
            account_external_id="1208160012345678",
            quantity="4",
            amount="400",
            trade_date="2026-05-10",
        )
        assert r.status_code == 200, r.text
    assert active_accounts(conn) == before
    assert active_accounts(conn)[0][4] == PAN
    assert units(conn, HDFC, PAN) == Decimal("14")
    assert units(conn, HDFC, OTHER_PAN) == Decimal("0")
    conn.close()


@pytest.mark.parametrize("kind", ["demat", "folio"])
def test_manual_entry_real_number_of_another_single_holder_is_refused(
    tmp_path: Path, kind: str
) -> None:
    cfg, conn = setup(tmp_path)
    if kind == "demat":
        with write_tx(conn):
            conn.execute(
                "INSERT OR IGNORE INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Primary', 1, '2026-01-01')",
                (PAN,),
            )
            conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, holding_pattern, owner_confirmed_at, status, created_at) "
                "VALUES ('demat', 'CDSL', '1208160012345678', ?, 'single', '2026-01-01', 'active', '2026-01-01')",
                (PAN,),
            )
        body = {
            "kind": "equity",
            "account_institution": "CDSL",
            "account_external_id": "1208160012345678",
        }
        expected_label = "CDSL · 1208160012345678"
    elif kind == "folio":
        raw = b"%PDF-1.4 folio-manual"
        model = _summary_cas("2026-04-30", "12345678/90", 10, pan=PAN)
        import_file(conn, cfg, raw, "folio.pdf", pan=PAN, cas_model=model)
        body = {
            "kind": "mutual_fund",
            "isin": FUND_ISIN,
            "ticker": "PPFAS",
            "name": "Made Up Fund",
            "account_institution": "PPFAS Mutual Fund",
            "account_external_id": "12345678/90",
        }
        expected_label = "PPFAS Mutual Fund · 12345678/90"
    before = counts(conn)
    with client_for(cfg, conn) as client:
        payload: dict[str, object] = {
            "pan": OTHER_PAN,
            "quantity": "4",
            "price": "100",
            "amount": "400",
            **body,
        }
        r = manual(client, **payload)
        assert r.status_code == 400, r.text
        detail = r.json()["detail"]
        assert f"Account {expected_label} belongs to PAN ******234F" in detail
        assert "******111Q" in detail
        assert PAN not in detail and OTHER_PAN not in detail
    assert counts(conn) == before
    accounts = active_accounts(conn)
    assert len(accounts) == 1 and accounts[0][4] == PAN
    conn.close()



@pytest.mark.parametrize("kind", ["demat", "folio"])
def test_manual_entry_is_refused_after_the_account_went_to_another_person(
    tmp_path: Path, kind: str
) -> None:
    """The chosen PAN counts, not the PAN an earlier file named for the account."""
    cfg, conn = setup(tmp_path)
    raw = b"%PDF-1.4 owner-change"
    body: dict[str, object]
    if kind == "demat":
        model = _demat_cas(
            "2026-04-30",
            bo_id="1208160012345678",
            owners=[DematOwner(name="Aarav Sharma", PAN=PAN)],
            shares=10,
        )
        import_file(conn, cfg, raw, "demat.pdf", pan=PAN, cas_model=model)
        body, isin = {"account_external_id": "1208160012345678", "amount": "400"}, HDFC
    elif kind == "folio":
        model = _summary_cas("2026-04-30", "12345678/90", 10, pan=PAN)
        import_file(conn, cfg, raw, "folio.pdf", pan=PAN, cas_model=model)
        body, isin = (
            {
                "kind": "mutual_fund",
                "isin": FUND_ISIN,
                "ticker": "PPFAS",
                "name": "Made Up Fund",
                "account_external_id": "12345678/90",
                "amount": "400",
            },
            FUND_ISIN,
        )

    (account_id, *_rest, owner), = active_accounts(conn)
    assert owner == PAN
    with client_for(cfg, conn) as client:
        moved = client.post(
            f"/api/settings/accounts/{account_id}/reassign-pan",
            json={"owner_pan": OTHER_PAN},
            headers=ORIGIN,
        )
        assert moved.status_code == 200, moved.text
        accounts, before = active_accounts(conn), counts(conn)
        refused = manual(client, pan=PAN, quantity="4", trade_date="2026-05-10", **body)
        assert refused.status_code == 400, refused.text
        detail = refused.json()["detail"]
        assert "belongs to PAN ******111Q, but this entry is for PAN ******234F" in detail
        assert "file" not in detail
        assert PAN not in detail and OTHER_PAN not in detail
        assert counts(conn) == before and active_accounts(conn) == accounts
        # The present owner can still add to it.
        added = manual(client, pan=OTHER_PAN, quantity="4", trade_date="2026-05-10", **body)
        assert added.status_code == 200, added.text
    assert active_accounts(conn) == accounts
    if isin:
        assert units(conn, isin, OTHER_PAN) == Decimal("14")
        assert units(conn, isin, PAN) == Decimal("0")
    conn.close()


@pytest.mark.parametrize("typed", ["1208160012345678", " 12081600 12345678 "])
def test_depository_number_is_recognised_without_the_depository(
    tmp_path: Path, typed: str
) -> None:
    cfg, conn = setup(tmp_path)
    model = _demat_cas(
        "2026-04-30",
        bo_id="1208160012345678",
        owners=[DematOwner(name="Aarav Sharma", PAN=PAN)],
        shares=10,
    )
    import_file(conn, cfg, b"%PDF-1.4 number", "demat.pdf", pan=PAN, cas_model=model)
    accounts, before = active_accounts(conn), counts(conn)
    with client_for(cfg, conn) as client:
        other = manual(
            client, pan=OTHER_PAN, account_external_id=typed, quantity="4", amount="400",
            trade_date="2026-05-10",
        )
        assert other.status_code == 400, other.text
        assert counts(conn) == before
        own = manual(
            client, pan=PAN, account_external_id=typed, quantity="4", amount="400",
            trade_date="2026-05-10",
        )
        assert own.status_code == 200, own.text
    assert active_accounts(conn) == accounts
    assert units(conn, HDFC, PAN) == Decimal("14")
    conn.close()


@pytest.mark.parametrize("institution", [None, "Made Up Broking"])
def test_typed_name_finds_this_persons_account_of_a_file(
    tmp_path: Path, institution: str | None
) -> None:
    """Review of PR #157: the entry went to a new account and the gain was wrong."""
    cfg, conn = setup(tmp_path)
    raw = chavanni(
        equity_row("HOME-1", PAN, "10", "2024-04-10", institution=institution),
        equity_row("HOME-1", PAN, "10", "2025-06-10", institution=institution, event_type="SELL"),
        header=csv_header(institution=institution is not None),
    )
    import_file(conn, cfg, raw, "a.csv", pan=PAN)
    accounts = active_accounts(conn)
    with client_for(cfg, conn) as client:
        r = manual(
            client, account_external_id="home-1", price="50", amount="500", trade_date="2023-04-10"
        )
        assert r.status_code == 200, r.text
    assert active_accounts(conn) == accounts
    rep = replay_lots(load_ledger(conn))
    assert [lot.acq_date.isoformat() for lot in rep.open_lots] == ["2024-04-10"]
    conn.close()


def test_file_after_manual_entry_uses_the_same_account(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    with client_for(cfg, conn) as client:
        assert manual(client).status_code == 200
        assert manual(client, pan=OTHER_PAN, quantity="4", amount="400").status_code == 200
    accounts = active_accounts(conn)
    raw = chavanni(
        equity_row("HOME-1", PAN, "2", "2026-05-10"),
        equity_row("HOME-1", OTHER_PAN, "3", "2026-05-10"),
    )
    import_file(conn, cfg, raw, "both.csv")
    assert active_accounts(conn) == accounts
    assert units(conn, HDFC, PAN) == Decimal("12")
    assert units(conn, HDFC, OTHER_PAN) == Decimal("7")
    conn.close()


def test_two_own_accounts_with_one_name_are_chosen_from_the_list(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    for number, institution in enumerate(("Broking A", "Broking B"), start=1):
        raw = chavanni(
            equity_row("HOME-1", PAN, "10", f"2026-04-1{number}", institution=institution),
            header=csv_header(institution=True),
        )
        import_file(conn, cfg, raw, f"{number}.csv", pan=PAN)
    accounts, before = active_accounts(conn), counts(conn)
    with client_for(cfg, conn) as client:
        unclear = manual(client, quantity="4", amount="400", trade_date="2026-05-10")
        assert unclear.status_code == 400, unclear.text
        assert "Broking A · HOME-1, Broking B · HOME-1" in unclear.json()["detail"]
        assert PAN not in unclear.json()["detail"]
        assert counts(conn) == before
        picked = manual(
            client, quantity="4", amount="400", trade_date="2026-05-10",
            account_external_id=None, account_id=str(accounts[1][0]),
        )
        assert picked.status_code == 200, picked.text
        assert picked.json()["account_id"] == accounts[1][0]
    assert active_accounts(conn) == accounts
    conn.close()


FUND_ENTRY: dict[str, object] = {
    "kind": "mutual_fund", "isin": FUND_ISIN, "ticker": None, "name": "Made Up Fund",
    "price": "50", "amount": "500", "trade_date": "2023-04-10",
}


@pytest.mark.parametrize("number", ["12345678", "12345678/90"])
def test_folio_number_of_several_own_accounts_is_chosen_from_the_list(
    tmp_path: Path, number: str
) -> None:
    """Fix check of PR #157: the entry went into the folio although a broker account held it."""
    cfg, conn = setup(tmp_path)
    # An equity row under the same number makes the broker account; a mutual-fund CSV row with
    # a folio number now goes to a folio account, the same as a hand entry.
    raw = chavanni(
        equity_row(number, PAN, "10", "2024-04-10", kind="equity", isin=FUND_ISIN, ticker="",
                   name="Made Up Fund"),
    )
    import_file(conn, cfg, raw, "broker.csv", pan=PAN)
    model = _summary_cas("2026-04-30", number, 7, pan=PAN, isin=HDFC_FUND_ISIN)
    import_file(conn, cfg, b"%PDF-1.4 same-number", "cas.pdf", pan=PAN, cas_model=model)
    accounts = active_accounts(conn)
    assert len(accounts) == 2
    with client_for(cfg, conn) as client:
        # Only the broker account holds funds of this fund house.
        r = manual(client, **{**FUND_ENTRY, "account_external_id": number})
        assert r.status_code == 200, r.text
        assert r.json()["account_kind"] == "demat"
        r = manual(client, **{**FUND_ENTRY, "account_external_id": number, "isin": HDFC_FUND_ISIN})
        assert r.status_code == 200, r.text
        assert r.json()["account_kind"] == "mf_folio"
        before = counts(conn)
        for isin in (None, "INF200K01234"):
            r = manual(client, **{**FUND_ENTRY, "account_external_id": number, "isin": isin})
            assert r.status_code == 400, r.text
            assert "more than one account called" in r.json()["detail"]
        assert counts(conn) == before
    assert active_accounts(conn) == accounts
    conn.close()


def test_folio_number_at_two_fund_houses_follows_the_isin(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'A', 1, '2026-01-01')",
            (PAN,),
        )
        for institution in ("HDFC Mutual Fund", "PPFAS Mutual Fund"):
            conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, holding_pattern, "
                "owner_confirmed_at, status, created_at) VALUES "
                "('mf_folio', ?, '12345678', ?, 'single', '2026-01-01', 'active', '2026-01-01')",
                (institution, PAN),
            )
    hdfc, ppfas = (a[0] for a in active_accounts(conn))
    with client_for(cfg, conn) as client:
        for account_id, isin in ((hdfc, HDFC_FUND_ISIN), (ppfas, FUND_ISIN)):
            first = manual(client, **{**FUND_ENTRY, "isin": isin, "account_id": account_id})
            assert first.status_code == 200, first.text
        for account_id, isin in ((hdfc, HDFC_FUND_ISIN), (ppfas, FUND_ISIN)):
            r = manual(
                client,
                **{**FUND_ENTRY, "isin": isin, "account_external_id": "12345678",
                   "trade_date": "2024-04-10"},
            )
            assert r.status_code == 200, r.text
            assert r.json()["account_id"] == account_id
    conn.close()


def test_picked_account_must_fit_the_person_and_the_asset(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    epf = {
        "kind": "epf", "event_type": "CONTRIBUTION", "isin": None, "ticker": None,
        "name": "Employees Provident Fund", "quantity": "1", "price": "1", "amount": "1000",
    }
    with client_for(cfg, conn) as client:
        shares = manual(client).json()["account_id"]
        fund = manual(client, **epf).json()["account_id"]
        accounts, before = active_accounts(conn), counts(conn)
        for pan, account_id, extra in (
            (OTHER_PAN, shares, {}),
            (PAN, fund, {}),
            (PAN, shares, epf),
            (PAN, 9999, {}),
        ):
            r = manual(client, pan=pan, account_id=account_id, **extra)
            assert r.status_code == 400, r.text
            assert counts(conn) == before and active_accounts(conn) == accounts
    conn.close()


def test_spaces_around_an_account_name_do_not_make_a_second_account(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    with client_for(cfg, conn) as client:
        first = manual(client)
        second = manual(client, account_external_id="  HOME-1 ", trade_date="2026-04-11")
        blank = manual(client, account_external_id="   ", trade_date="2026-04-12")
    assert first.json()["account_id"] == second.json()["account_id"]
    assert blank.json()["account_external_id"] == "MANUAL-234F"
    conn.close()


def test_manual_folio_with_default_institution_still_refuses_other_pan(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = b"%PDF-1.4 folio-manual-default"
    model = _summary_cas("2026-04-30", "12345678/90", 10, pan=PAN)
    import_file(conn, cfg, raw, "folio.pdf", pan=PAN, cas_model=model)
    before = counts(conn)
    with client_for(cfg, conn) as client:
        r = manual(
            client,
            pan=OTHER_PAN,
            kind="mutual_fund",
            isin=FUND_ISIN,
            ticker="PPFAS",
            name="Made Up Fund",
            account_external_id="12345678/90",
            quantity="4",
            amount="400",
        )
        assert r.status_code == 400, r.text
        assert "belongs to PAN ******234F" in r.json()["detail"]
        assert "******111Q" in r.json()["detail"]
    assert counts(conn) == before
    conn.close()


# --------------------------------------------------------------------------------------
# File after manual entry and the other way round, undo, edit/delete
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("file_first", [False, True])
def test_file_and_manual_entry_same_account_for_same_person(
    tmp_path: Path, file_first: bool
) -> None:
    cfg, conn = setup(tmp_path)
    raw = chavanni(
        equity_row("HOME-1", PAN, "10", "2026-04-10", institution="Manual"),
        header=csv_header(institution=True),
    )
    with client_for(cfg, conn) as client:
        if file_first:
            import_file(conn, cfg, raw, "asha.csv", pan=PAN)
            r = manual(client, pan=PAN, account_institution="Manual", quantity="4", amount="400", trade_date="2026-05-10")
            assert r.status_code == 200, r.text
        else:
            r = manual(client, pan=PAN, account_institution="Manual", quantity="4", amount="400", trade_date="2026-05-10")
            assert r.status_code == 200, r.text
            import_file(conn, cfg, raw, "asha.csv", pan=PAN)
    assert len(active_accounts(conn)) == 1
    assert units(conn, HDFC, PAN) == Decimal("14")
    assert r.json()["account_id"] == active_accounts(conn)[0][0]
    conn.close()


@pytest.mark.parametrize("file_first", [False, True])
def test_epf_file_and_manual_entry_same_account_for_same_person(
    tmp_path: Path, file_first: bool
) -> None:
    cfg, conn = setup(tmp_path)
    raw = chavanni(
        ("EPF-1", PAN, "epf", "", "", "EPF", "CONTRIBUTION", "2026-04-06", "1", "1", "1000", "0"),
    )
    with client_for(cfg, conn) as client:
        if file_first:
            import_file(conn, cfg, raw, "epf.csv", pan=PAN)
            r = manual(
                client, pan=PAN, kind="epf", account_institution="Manual", account_external_id="EPF-1",
                ticker="", isin=None, name="EPF", event_type="CONTRIBUTION",
                quantity="1", price="1", amount="400",
            )
            assert r.status_code == 200, r.text
        else:
            r = manual(
                client, pan=PAN, kind="epf", account_institution="Manual", account_external_id="EPF-1",
                ticker="", isin=None, name="EPF", event_type="CONTRIBUTION",
                quantity="1", price="1", amount="400",
            )
            assert r.status_code == 200, r.text
            import_file(conn, cfg, raw, "epf.csv", pan=PAN)
    assert len(active_accounts(conn)) == 1
    total = conn.execute(
        "SELECT SUM(CAST(le.amount AS REAL)) FROM ledger_events le JOIN accounts a ON a.id = le.account_id "
        "WHERE le.event_type != 'REVERSAL' AND a.owner_pan = ?",
        (PAN,),
    ).fetchone()[0]
    assert total == 1400.0
    conn.close()


def test_undo_of_file_after_manual_entry_keeps_manual_in_same_account(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    with client_for(cfg, conn) as client:
        r = manual(client, pan=PAN, account_institution="Manual", quantity="4", amount="400", trade_date="2026-05-10")
        assert r.status_code == 200, r.text
        raw = chavanni(
            equity_row("HOME-1", PAN, "10", "2026-04-10", institution="Manual"),
            header=csv_header(institution=True),
        )
        _, res = import_file(conn, cfg, raw, "asha.csv", pan=PAN)
        assert units(conn, HDFC, PAN) == Decimal("14")
        reverse_import(conn, res.import_file_id)
    assert units(conn, HDFC, PAN) == Decimal("4")
    assert len(active_accounts(conn)) == 1
    assert r.json()["account_id"] == active_accounts(conn)[0][0]
    conn.close()


def test_edit_and_delete_never_move_an_entry_to_another_account(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    with client_for(cfg, conn) as client:
        r1 = manual(client, pan=PAN, quantity="10", amount="1000")
        r2 = manual(client, pan=OTHER_PAN, quantity="4", amount="400")
        assert r1.status_code == 200 and r2.status_code == 200
        ev_id = int(r1.json()["event_id"])
        acc_id = int(r1.json()["account_id"])
        other_acc_id = int(r2.json()["account_id"])
        # Edit A's row while B's same-named account exists.
        r = client.patch(
            f"/api/events/{ev_id}",
            json={"quantity": "12", "amount": "1200", "price": "100"},
            headers=ORIGIN,
        )
        assert r.status_code == 200, r.text
        new_id = int(r.json()["id"])
        assert int(
            conn.execute("SELECT account_id FROM ledger_events WHERE id = ?", (new_id,)).fetchone()[0]
        ) == acc_id
        # Even if the account's owner is changed, editing and deleting stay on that account.
        with write_tx(conn):
            conn.execute("UPDATE accounts SET owner_pan = ? WHERE id = ?", (OTHER_PAN, acc_id))
        r = client.patch(
            f"/api/events/{new_id}",
            json={"quantity": "13", "amount": "1300", "price": "100"},
            headers=ORIGIN,
        )
        assert r.status_code == 200, r.text
        newest_id = int(r.json()["id"])
        assert int(
            conn.execute("SELECT account_id FROM ledger_events WHERE id = ?", (newest_id,)).fetchone()[0]
        ) == acc_id
        r = client.delete(f"/api/events/{newest_id}", headers=ORIGIN)
        assert r.status_code == 200, r.text
        assert int(
            conn.execute(
                "SELECT account_id FROM ledger_events WHERE event_type = 'REVERSAL' AND related_event_id = ?",
                (newest_id,),
            ).fetchone()[0]
        ) == acc_id
    acc_ids = {a[0] for a in active_accounts(conn)}
    assert acc_ids == {acc_id, other_acc_id}
    conn.close()


def test_manual_folio_at_another_unnamed_fund_house_gets_own_folio(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    import_file(
        conn,
        cfg,
        b"%PDF-1.4 first-house",
        "first-house.pdf",
        pan=PAN,
        cas_model=_mf_pseudo_cas("2026-04-30", "12345678", 10, pan=PAN, isin=FUND_ISIN),
    )
    with client_for(cfg, conn) as client:
        r = manual(
            client,
            pan=OTHER_PAN,
            kind="mutual_fund",
            isin=HDFC_FUND_ISIN,
            ticker="",
            name="Other House Fund",
            account_institution="Mutual Fund",
            account_external_id="12345678",
            quantity="4",
            amount="400",
        )
        assert r.status_code == 200, r.text
        assert r.json()["account_kind"] == "mf_folio"
        assert r.json()["account_institution"] == "Mutual Fund (111Q)"
        assert r.json()["account_external_id"] == "12345678"
        # A later manual entry for the same person finds that own folio again.
        r2 = manual(
            client,
            pan=OTHER_PAN,
            kind="mutual_fund",
            isin=HDFC_FUND_ISIN,
            ticker="",
            name="Other House Fund",
            account_institution="Mutual Fund",
            account_external_id="12345678",
            quantity="6",
            amount="600",
            trade_date="2026-05-10",
        )
        assert r2.status_code == 200, r2.text
        assert r2.json()["account_id"] == r.json()["account_id"]
    assert units(conn, FUND_ISIN, PAN) == Decimal("10")
    assert units(conn, HDFC_FUND_ISIN, OTHER_PAN) == Decimal("10")
    assert len(active_accounts(conn)) == 2
    conn.close()


# --------------------------------------------------------------------------------------
# Archive round trip
# --------------------------------------------------------------------------------------


def test_archive_round_trip_keeps_same_named_manual_accounts(tmp_path: Path) -> None:
    src, src_conn = setup(tmp_path / "src")
    with client_for(src, src_conn) as client:
        r1 = manual(client, pan=PAN, quantity="10", amount="1000")
        r2 = manual(client, pan=OTHER_PAN, quantity="4", amount="400")
        assert r1.status_code == 200 and r2.status_code == 200
    src_accounts = active_accounts(src_conn)
    archive = export_ledger_archive(src_conn)
    src_conn.close()

    dst, dst_conn = setup(tmp_path / "dst")
    try:
        prev = preview_import(dst_conn, archive, "chavanni_ledger.zip")
        commit_import(dst_conn, dst, prev, archive)
        assert active_accounts(dst_conn) == src_accounts
        assert units(dst_conn, HDFC, PAN) == Decimal("10")
        assert units(dst_conn, HDFC, OTHER_PAN) == Decimal("4")
    finally:
        dst_conn.close()


# --------------------------------------------------------------------------------------
# Random: manual entries mixed with files, units per person against a plain sum
# --------------------------------------------------------------------------------------


def test_random_manual_entries_mixed_with_files_add_up_per_person(tmp_path: Path) -> None:
    rng = random.Random(153)
    pans = [PAN, OTHER_PAN, SAME_LAST_PAN]
    names = ["HOME-1", "HOME-2", ""]
    for seq in range(2):
        cfg, conn = setup(tmp_path / f"rand{seq}")
        expected = {pan: Decimal("0") for pan in pans}
        active_files: list[tuple[int, dict[str, Decimal]]] = []
        with client_for(cfg, conn) as client:
            for step in range(24):
                choice = rng.choice(["manual", "file", "family", "undo"])
                if choice == "manual":
                    pan = rng.choice(pans)
                    name = rng.choice(names)
                    qty = Decimal(rng.randint(1, 5))
                    r = manual(
                        client,
                        pan=pan,
                        account_institution="Manual",
                        account_external_id=name or None,
                        quantity=str(qty),
                        amount=str(qty * 100),
                        trade_date=f"2026-{4 + (step % 8):02d}-{(step % 27) + 1:02d}",
                    )
                    assert r.status_code == 200, (seq, step, r.text)
                    expected[pan] += qty
                elif choice == "file":
                    pan = rng.choice(pans)
                    name = rng.choice([n for n in names if n])
                    qty = Decimal(rng.randint(1, 5))
                    raw = chavanni(
                        equity_row(name, pan, str(qty), f"2026-{4 + (step % 8):02d}-{(step % 27) + 1:02d}", institution="Manual"),
                        header=csv_header(institution=True),
                    )
                    _, res = import_file(conn, cfg, raw, f"f{seq}-{step}.csv", pan=pan)
                    active_files.append((res.import_file_id, {pan: qty}))
                    expected[pan] += qty
                elif choice == "family":
                    name = rng.choice([n for n in names if n])
                    p1, p2 = rng.sample(pans, 2)
                    q1, q2 = Decimal(rng.randint(1, 5)), Decimal(rng.randint(1, 5))
                    day = f"2026-{4 + (step % 8):02d}-{(step % 27) + 1:02d}"
                    raw = chavanni(
                        equity_row(name, p1, str(q1), day, institution="Manual"),
                        equity_row(name, p2, str(q2), day, institution="Manual"),
                        header=csv_header(institution=True),
                    )
                    _, res = import_file(conn, cfg, raw, f"fam{seq}-{step}.csv")
                    active_files.append((res.import_file_id, {p1: q1, p2: q2}))
                    expected[p1] += q1
                    expected[p2] += q2
                elif active_files:
                    idx = rng.randrange(len(active_files))
                    import_id, added = active_files.pop(idx)
                    reverse_import(conn, import_id)
                    for pan, qty in added.items():
                        expected[pan] -= qty
                for pan in pans:
                    assert units(conn, HDFC, pan) == expected[pan], (
                        seq,
                        step,
                        choice,
                        pan,
                        expected,
                    )
        # No account of one person holds another person's rows.
        bad = conn.execute(
            "SELECT count(*) FROM ledger_events le JOIN accounts a ON a.id = le.account_id "
            "WHERE le.event_type != 'REVERSAL' AND a.owner_pan IS NOT NULL "
            "AND le.account_id NOT IN (SELECT id FROM accounts WHERE owner_pan = a.owner_pan)"
        ).fetchone()[0]
        assert bad == 0
        conn.close()
