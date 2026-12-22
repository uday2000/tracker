"""Import guidance and reread row visibility. All data is made up."""

from __future__ import annotations

import dataclasses
import json
import random
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from chavanni.core.ingest.file_guidance import inspect_file
from chavanni.core.ingest.models import ParsedInstrument
from chavanni.core.ingest.pipeline import (
    commit_import,
    commit_reread_import,
    preview_import,
    reread_import_preview,
    reverse_import,
)
from chavanni.core.ingest.pipeline.common import _find_existing_instrument
from chavanni.core.ingest.pipeline.preview import _holding_change_notices
from chavanni.core.ledger.mutations import delete_events, edit_event, remove_instrument_events
from tests.ingest.test_import_guidance import (
    HDFC,
    INFY,
    ORIGIN,
    PAN,
    REL,
    chavanni_file,
    client_for,
    setup,
    units,
    zerodha,
)
from tests.ingest.test_reread_import_guidance import (
    OTHER_PAN,
    _file_rows,
    commit_preview_api,
    import_with_statement,
    mutate_event,
    old_statement,
    reread_api,
)


def test_ticker_fallback_does_not_match_a_different_exchange(tmp_path: Path) -> None:
    _cfg, conn = setup(tmp_path)
    try:
        conn.execute(
            "INSERT INTO instruments (kind, ticker, exchange, name) VALUES (?, ?, ?, ?)",
            ("equity", "XYZ", "BSE", "XYZ Limited"),
        )
        nse = ParsedInstrument(
            instrument_key="NSE:XYZ",
            kind="equity",
            isin=None,
            amfi_code=None,
            ticker="XYZ",
            exchange="NSE",
            name="XYZ",
        )
        bse = dataclasses.replace(nse, instrument_key="BSE:XYZ", exchange="BSE")
        assert _find_existing_instrument(conn, nse) is None
        assert _find_existing_instrument(conn, bse)["exchange"] == "BSE"
    finally:
        conn.close()


def test_many_holding_changes_report_position_counts_and_before_after_units() -> None:
    affected = [
        (
            f"Security {index}",
            Decimal("26"),
            Decimal("26"),
            "equity",
            Decimal("100"),
            Decimal("126"),
            Decimal("126"),
        )
        for index in range(5)
    ]
    notices = _holding_change_notices(affected)
    assert notices[0] == "Holdings change: 5 holdings increase."
    assert "Security 0: 100 → 126 units (adds 26 units)." in notices
    assert len(notices) == 6
    assert _holding_change_notices(affected + affected)[0] == "Holdings change: 10 holdings increase."
    assert len(_holding_change_notices(affected + affected)) == 1

    conditional = _holding_change_notices(
        [
            (
                "XYZ",
                Decimal("26"),
                Decimal("0"),
                "equity",
                Decimal("100"),
                Decimal("126"),
                Decimal("100"),
            )
        ]
    )
    assert conditional[0] == (
        "Holdings change if added: 1 holding increases; if skipped: 1 unchanged."
    )
    assert conditional[1] == (
        "XYZ: if added, 100 → 126 units; if skipped, 100 → 100 units."
    )


def _import(conn, cfg, raw: bytes, name: str, *, pan: str = PAN, **extra):
    prev = preview_import(conn, raw, name)
    return commit_import(
        conn,
        cfg,
        prev,
        raw,
        pan_confirmations={u.account_key: pan for u in prev.unconfirmed_accounts},
        **extra,
    )


CHAVANNI_OF_PAN = (
    "asha.csv",
    chavanni_file(
        ("ACC-A", PAN, "equity", HDFC, "HDFCBANK", "HDFC Bank Ltd", "BUY", "2026-04-10", "10", "100", "1000", "0")
    ),
)
DPC9_OF_PAN = (
    "asha.dpc9",
    (
        f"01~1208160012345678~{PAN}~2026-04-30\n"
        f"05~{HDFC}~HDFCBANK~CR~2026-04-11~10~0\n"
        f"04~{HDFC}~HDFCBANK~10~1000~2026-04-30\n"
    ).encode(),
)


@pytest.mark.parametrize(("name", "raw"), [CHAVANNI_OF_PAN, DPC9_OF_PAN])
def test_pan_in_the_file_counts_even_when_the_request_sends_another(
    tmp_path: Path, name: str, raw: bytes
) -> None:
    cfg, conn = setup(tmp_path)
    ravi = zerodha(("RELIANCE", REL, "2026-04-01", "buy", "1", "100.00", ""))
    _import(conn, cfg, ravi, "ravi.csv", pan=OTHER_PAN)
    ravi_account = int(
        conn.execute("SELECT id FROM accounts WHERE owner_pan = ?", (OTHER_PAN,)).fetchone()[0]
    )
    upload = {"file": (name, raw, "text/csv")}
    with client_for(cfg, conn) as client:
        plain = client.post("/api/imports/preview", files=upload, headers=ORIGIN)
        assert plain.status_code == 200, plain.text
        key = plain.json()["unconfirmed_accounts"][0]["account_key"]
        linked = {key: ravi_account}
        sent = {key: OTHER_PAN}  # what the Inbox fills in when Ravi's account is chosen
        form = {"account_overrides": json.dumps(linked), "pan_confirmations": json.dumps(sent)}

        preview = client.post("/api/imports/preview", files=upload, data=form, headers=ORIGIN)
        commit = commit_preview_api(
            client, plain.json(), account_overrides=linked, pan_confirmations=sent
        )
        for refused in (preview, commit):
            assert refused.status_code == 400, refused.text
            assert "The file names PAN ******234F" in refused.text
            assert PAN not in refused.text and OTHER_PAN not in refused.text
        assert units(conn, HDFC, pan=OTHER_PAN) == 0

        # The same when the file is read again.
        answers = {
            g["group_key"]: "add" for g in plain.json()["depository_groups"] if g["needs_answer"]
        }
        done = commit_preview_api(
            client, plain.json(), pan_confirmations={key: PAN}, depository_answers=answers
        )
        assert done.status_code == 200, done.text
        import_id = conn.execute("SELECT MAX(id) FROM import_files").fetchone()[0]
        reread = reread_api(client, int(import_id), **form)
        assert reread.status_code == 400, reread.text
    assert units(conn, HDFC, pan=PAN) == Decimal("10")
    assert units(conn, HDFC, pan=OTHER_PAN) == 0


def test_undo_still_works_after_a_linked_account_got_another_owner(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    first = _import(
        conn, cfg, zerodha(("RELIANCE", REL, "2026-04-01", "buy", "1", "100.00", "")), "first.csv"
    )
    account = int(conn.execute("SELECT id FROM accounts").fetchone()[0])
    name, raw = CHAVANNI_OF_PAN
    key = preview_import(conn, raw, name).accounts[0].account_key
    prev = preview_import(conn, raw, name, account_overrides={key: account})
    commit_import(conn, cfg, prev, raw, account_overrides={key: account})
    assert units(conn, HDFC) == Decimal("10")
    with client_for(cfg, conn) as client:
        moved = client.post(
            f"/api/settings/accounts/{account}/reassign-pan",
            json={"owner_pan": OTHER_PAN},
            headers=ORIGIN,
        )
        assert moved.status_code == 200, moved.text
    reverse_import(conn, first.import_file_id)
    assert units(conn, HDFC, pan=OTHER_PAN) == Decimal("10")
    assert units(conn, REL, pan=OTHER_PAN) == 0


@pytest.mark.parametrize(
    "cell",
    [
        "Client name: आशा शर्मा",
        "Folio number: १२३४५६७",
        "खाता संख्या १२३४५ Account number",
        "Folio １２３４５",
        "Name Ａｓｈａ",
        "Client name Ашa",
    ],
)
@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_words_and_digits_of_other_scripts_are_never_shown(cell: str, encoding: str) -> None:
    inspection = inspect_file(f"{cell},PAN,Date,Quantity\n".encode(encoding), "made-up.csv")
    assert cell not in " ".join(inspection.columns)
    assert set(inspection.columns) <= {"PAN", "Date", "Quantity"}


@pytest.mark.parametrize(
    ("saved", "changed", "before", "after"),
    # The broker bought 4 and the demat received 6: the other 2 are the question.
    [("add", "skip", 2, 0), ("skip", "add", 0, 2)],
)
def test_changed_depository_answer_shows_the_units_before_commit(
    tmp_path: Path, saved: str, changed: str, before: int, after: int
) -> None:
    cfg, conn = setup(tmp_path)
    _import(
        conn, cfg, zerodha(("RELIANCE", REL, "2026-04-10", "buy", "4", "1000.00", "T1")), "tb.csv"
    )
    dpc9 = (
        f"01~1208160012345678~~2026-04-30\n"
        f"05~{REL}~RELIANCE~CR~2026-04-11~6~0\n"
        f"04~{REL}~RELIANCE~10~10000~2026-04-30\n"
    ).encode()
    prev = preview_import(conn, dpc9, "cdsl.dpc9")
    (group,) = [g for g in prev.depository_groups if g.needs_answer]
    done = commit_import(
        conn,
        cfg,
        prev,
        dpc9,
        pan_confirmations={u.account_key: PAN for u in prev.unconfirmed_accounts},
        depository_answers={group.group_key: saved},
    )
    assert units(conn, REL) == 4 + before
    with client_for(cfg, conn) as client:
        first = reread_api(client, done.import_file_id).json()
        assert first["reread"]["nothing_changes"] is True
        assert first["reread"]["unanswered"] is False
        (key,) = first["reread"]["starting_depository_answers"]
        refused = commit_preview_api(client, first, depository_answers={key: changed})
        assert refused.status_code == 400, refused.text
        assert units(conn, REL) == 4 + before

        second = reread_api(
            client, done.import_file_id, depository_answers=json.dumps({key: changed})
        ).json()
        assert second["reread"]["nothing_changes"] is False
        (change,) = second["reread"]["holding_changes"]
        assert (change["units_before"], change["units_after"]) == (str(before), str(after))
        ok = commit_preview_api(client, second, depository_answers={key: changed})
        assert ok.status_code == 200, ok.text
    assert units(conn, REL) == 4 + after


def test_unanswered_question_is_not_shown_as_if_it_was_answered(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    dpc9 = (
        f"01~1208160012345678~{PAN}~2026-04-30\n"
        f"05~{REL}~RELIANCE~CR~2026-04-11~6~0\n"
        f"04~{REL}~RELIANCE~10~10000~2026-04-30\n"
    ).encode()
    done = _import(conn, cfg, dpc9, "cdsl.dpc9")
    # Imported later, so the question exists only when the CDSL file is read again.
    tradebook = zerodha(("RELIANCE", REL, "2026-04-10", "buy", "4", "1000.00", "T1"))
    later = preview_import(conn, tradebook, "tb.csv")
    _import(
        conn,
        cfg,
        tradebook,
        "tb.csv",
        depository_answers={g.group_key: "add" for g in later.depository_groups if g.needs_answer},
    )
    with client_for(cfg, conn) as client:
        body = reread_api(client, done.import_file_id).json()
        asked = [g for g in body["depository_groups"] if g["needs_answer"]]
        assert len(asked) == 1
        assert body["reread"]["unanswered"] is True
        assert body["reread"]["holding_changes"] == []
        assert body["reread"]["nothing_changes"] is False
        refused = commit_preview_api(client, body)
        assert refused.status_code == 400, refused.text


def test_deleted_row_that_comes_back_with_other_details_needs_the_tick(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = _file_rows(
        ("2026-04-10", "10", "100.00"), ("2026-04-11", "30", "100.00"), ("2026-04-12", "50", "100.00")
    )

    def without_details(events):
        return [dataclasses.replace(ev, detail={}) for ev in events]

    import_with_statement(conn, cfg, raw, "f.csv", old_statement(raw, "f.csv", without_details))
    row = conn.execute("SELECT id FROM ledger_events WHERE quantity = '30'").fetchone()[0]
    assert delete_events(conn, [int(row)]) == 1
    assert units(conn, HDFC) == Decimal("60")
    import_id = int(conn.execute("SELECT id FROM import_files").fetchone()[0])
    with client_for(cfg, conn) as client:
        body = reread_api(client, import_id).json()
        assert [e["kind"] for e in body["reread"]["lost_edits"]] == ["delete"]
        refused = commit_preview_api(client, body)
        assert refused.status_code == 400, refused.text
        assert units(conn, HDFC) == Decimal("60")
        ok = commit_preview_api(client, body, confirm_lost_edits=True)
        assert ok.status_code == 200, ok.text
    assert units(conn, HDFC) == Decimal("90")


def test_removed_holding_that_comes_back_needs_the_tick(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = _file_rows(("2026-04-10", "10", "100.00"))
    done = _import(conn, cfg, raw, "f.csv")
    instrument = int(conn.execute("SELECT id FROM instruments WHERE isin = ?", (HDFC,)).fetchone()[0])
    remove_instrument_events(conn, instrument, ignore_future_imports=False)
    assert units(conn, HDFC) == 0
    with client_for(cfg, conn) as client:
        body = reread_api(client, done.import_file_id).json()
        assert len(body["reread"]["lost_edits"]) == 1
        refused = commit_preview_api(client, body)
        assert refused.status_code == 400, refused.text
        assert units(conn, HDFC) == 0
        ok = commit_preview_api(client, body, confirm_lost_edits=True)
        assert ok.status_code == 200, ok.text
    assert units(conn, HDFC) == Decimal("10")


def test_unchanged_file_says_nothing_changes_when_another_file_holds_the_same_stock(
    tmp_path: Path,
) -> None:
    cfg, conn = setup(tmp_path)
    april = _import(conn, cfg, _file_rows(("2026-04-10", "10", "100.00")), "april.csv")
    _import(conn, cfg, _file_rows(("2026-05-10", "25", "100.00")), "may.csv")
    with client_for(cfg, conn) as client:
        body = reread_api(client, april.import_file_id).json()
        assert body["reread"]["nothing_changes"] is True
        assert body["reread"]["holding_changes"] == []


def test_statements_with_and_without_a_value_can_be_read_again(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    done = _import(conn, cfg, _file_rows(("2026-04-10", "10", "100.00")), "april.csv")
    account = int(conn.execute("SELECT id FROM accounts").fetchone()[0])
    instrument = int(conn.execute("SELECT id FROM instruments").fetchone()[0])
    columns = [r[1] for r in conn.execute("PRAGMA table_info(statement_snapshots)")]
    values = {
        "account_id": account,
        "instrument_id": instrument,
        "as_of": "2026-04-30",
        "reported_units": "10",
        "import_file_id": done.import_file_id,
        "created_at": "2026-05-01T00:00:00+00:00",
    }
    for kind, value in (("cdsl_dpc9", None), ("cdsl_dpc9", "1000")):
        row = {**values, "source_kind": kind, "reported_value": value}
        row = {k: v for k, v in row.items() if k in columns}
        conn.execute(
            f"INSERT INTO statement_snapshots ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
            tuple(row.values()),
        )
    conn.commit()
    with client_for(cfg, conn) as client:
        assert reread_api(client, done.import_file_id).status_code == 200


# --------------------------------------------------------------------------------------
# Third and fourth review: no deletion made by hand comes back without the tick
# --------------------------------------------------------------------------------------


def _id_of(conn, quantity: str) -> int:
    return int(
        conn.execute(
            "SELECT MAX(id) FROM ledger_events WHERE quantity = ? AND event_type != 'REVERSAL'",
            (quantity,),
        ).fetchone()[0]
    )


def _expect_tick(conn, cfg, import_id: int, before: str, after: str, **answers) -> None:
    """The re-read lists one lost deletion, is refused without the tick and gives `after` with it."""
    assert units(conn, HDFC) == Decimal(before)
    form = {k: json.dumps(v) for k, v in answers.items()}
    with client_for(cfg, conn) as client:
        body = reread_api(client, import_id, **form).json()
        assert [e["kind"] for e in body["reread"]["lost_edits"]] == ["delete"]
        refused = commit_preview_api(client, body, **answers)
        assert refused.status_code == 400, refused.text
        assert units(conn, HDFC) == Decimal(before)
        ok = commit_preview_api(client, body, confirm_lost_edits=True, **answers)
        assert ok.status_code == 200, ok.text
        assert units(conn, HDFC) == Decimal(after)
        # The deletion is gone now, so it isn't asked about a second time.
        again = reread_api(client, import_id, **form).json()
        assert again["reread"]["lost_edits"] == []


@pytest.mark.parametrize("whole_holding", [False, True])
def test_row_edited_and_then_deleted_is_listed(tmp_path: Path, whole_holding: bool) -> None:
    cfg, conn = setup(tmp_path)
    raw = _file_rows(("2025-05-01", "10", "100.00"), ("2025-05-05", "30", "100.00"))
    done = _import(conn, cfg, raw, "f.csv")
    edit_event(conn, _id_of(conn, "30"), trade_date="2025-05-06")
    if whole_holding:
        delete_events(conn, [_id_of(conn, "10")])
        instrument = int(conn.execute("SELECT id FROM instruments").fetchone()[0])
        remove_instrument_events(conn, instrument, ignore_future_imports=False)
        with client_for(cfg, conn) as client:
            body = reread_api(client, done.import_file_id).json()
            assert len(body["reread"]["lost_edits"]) == 2
            assert commit_preview_api(client, body).status_code == 400
        assert units(conn, HDFC) == 0
        return
    delete_events(conn, [_id_of(conn, "30")])
    _expect_tick(conn, cfg, done.import_file_id, "10", "40")


def test_deleted_row_is_listed_when_an_answer_takes_another_row_away(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    _import(conn, cfg, _file_rows(("2026-04-10", "12", "100.00")), "first.csv")
    raw = _file_rows(("2026-04-10", "12", "110.00"), ("2026-04-10", "30", "100.00"))
    prev = preview_import(conn, raw, "second.csv")
    # One stored row explains at most one row of the file (issue #187): the 12 row conflicts,
    # the 30 row is new.
    assert [d.status for d in prev.diff_events] == ["conflict", "new"]
    both = {0: "keep_both", 1: "keep_both"}
    done = _import(conn, cfg, raw, "second.csv", conflict_resolutions=both)
    delete_events(conn, [_id_of(conn, "30")])
    _expect_tick(
        conn, cfg, done.import_file_id, "24", "42", conflict_resolutions={"0": "skip"}
    )


def test_deleted_row_is_listed_when_the_parser_now_reads_another_date(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = _file_rows(("2026-04-10", "10", "100.00"), ("2026-04-11", "30", "100.00"))

    def wrong_date(events):
        return [events[0], mutate_event(events[1], trade_date=date(2026, 11, 4))]

    import_with_statement(conn, cfg, raw, "f.csv", old_statement(raw, "f.csv", wrong_date))
    delete_events(conn, [_id_of(conn, "30")])
    _expect_tick(conn, cfg, 1, "10", "40")


def test_deleted_row_of_another_file_stays_deleted_unless_this_file_skipped_its_own_for_it(
    tmp_path: Path,
) -> None:
    cfg, conn = setup(tmp_path)
    _import(conn, cfg, _file_rows(("2026-04-10", "10", "100.00")), "first.csv")
    same = _file_rows(("2026-04-10", "10", "100.00"), ("2026-04-20", "5", "100.00"))
    other = _file_rows(("2026-04-10", "10", "110.00"), ("2026-04-25", "3", "100.00"))
    same_id = _import(conn, cfg, same, "same.csv").import_file_id
    other_id = _import(conn, cfg, other, "other.csv").import_file_id  # its 10 is skipped
    assert units(conn, HDFC) == 18
    delete_events(conn, [_id_of(conn, "10")])
    with client_for(cfg, conn) as client:
        body = reread_api(client, same_id).json()
        assert body["reread"]["lost_edits"] == []
        assert body["reread"]["nothing_changes"] is True
    _expect_tick(conn, cfg, other_id, "8", "18")


def test_deleted_row_that_had_replaced_this_files_row_is_listed(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    first = _file_rows(("2026-05-04", "10", "100.00"), ("2026-05-20", "5", "100.00"))
    first_id = _import(conn, cfg, first, "first.csv").import_file_id
    second = _file_rows(("2026-05-04", "10", "110.00"), ("2026-05-25", "3", "100.00"))
    _import(conn, cfg, second, "second.csv", conflict_resolutions={0: "replace_existing"})
    delete_events(conn, [_id_of(conn, "10")])
    _expect_tick(conn, cfg, first_id, "8", "18")


@pytest.mark.parametrize("edit", [{"trade_date": "2026-05-06"}, {"price": "120.00"}])
def test_deleted_row_is_listed_after_the_file_that_also_had_it_is_undone(
    tmp_path: Path, edit: dict[str, str]
) -> None:
    cfg, conn = setup(tmp_path)
    shared = ("2026-05-04", "10", "100.00")
    may = _import(conn, cfg, _file_rows(shared, ("2026-05-20", "5", "100.00")), "may.csv")
    mayjun = _import(conn, cfg, _file_rows(shared, ("2026-06-20", "3", "100.00")), "mayjun.csv")
    edit_event(conn, _id_of(conn, "10"), **edit)
    delete_events(conn, [_id_of(conn, "10")])
    reverse_import(conn, may.import_file_id)
    _expect_tick(conn, cfg, mayjun.import_file_id, "3", "13")


@pytest.mark.parametrize("seed", range(12))
def test_no_deleted_row_comes_back_without_being_listed(tmp_path: Path, seed: int) -> None:
    """Random files that overlap, answers, edits, deletions and undo; one stock per trade.

    Every trade has a stock of its own, so the test needs no matching either: a deleted stock
    that has units again after the re-read must have been listed.
    """
    rng = random.Random(seed)
    cfg, conn = setup(tmp_path)
    isins = {REL: "RELIANCE", HDFC: "HDFCBANK", INFY: "INFY"}
    quantities = [(REL, "3"), (HDFC, "5"), (INFY, "7")]
    pool = [(isin, f"2026-04-{d:02d}", q) for d, (isin, q) in enumerate(quantities, start=1)]
    imports = []
    for name in ("a.csv", "b.csv", "c.csv"):
        rows = [
            (isins[isin], isin, day, "buy", q, rng.choice(["100.00", "110.00"]), "")
            for isin, day, q in rng.sample(pool, rng.randint(2, 3))
        ]
        raw = zerodha(*rows)
        prev = preview_import(conn, raw, name)
        answers = {
            d.row_index: rng.choice(["skip", "keep_both", "replace_existing"])
            for d in prev.diff_events
            if d.status == "conflict"
        }
        if prev.already_imported:
            continue
        imports.append(_import(conn, cfg, raw, name, conflict_resolutions=answers).import_file_id)
    active = (
        "SELECT le.id FROM ledger_events le WHERE le.event_type = 'BUY' AND NOT EXISTS ("
        "SELECT 1 FROM ledger_events r WHERE r.event_type = 'REVERSAL' AND r.related_event_id = le.id)"
    )
    for _ in range(rng.randint(2, 7)):
        ids = [int(r[0]) for r in conn.execute(active)]
        if not ids:
            break
        if rng.random() < 0.4:
            day, price = rng.randint(1, 9), str(rng.randint(200, 10**6))
            edit_event(conn, rng.choice(ids), trade_date=f"2026-04-{day:02d}", price=price)
        else:
            delete_events(conn, [rng.choice(ids)])
    if len(imports) > 1 and rng.random() < 0.5:
        reverse_import(conn, imports.pop(rng.randrange(len(imports))))
    reread_id = rng.choice(imports)
    before = {isin: units(conn, isin) for isin in isins}
    _prev, raw, context = reread_import_preview(conn, cfg, reread_id)
    listed = {e.instrument for e in context.lost_edits if e.kind == "delete"}
    commit_reread_import(conn, cfg, _prev, raw, context, confirm_lost_edits=True)
    hand_deleted = {
        r[0]
        for r in conn.execute(
            "SELECT i.name FROM ledger_events rev JOIN instruments i ON i.id = rev.instrument_id "
            "WHERE json_extract(rev.detail, '$.user_deleted') = 1"
        )
    }
    for isin, name in isins.items():
        if name in hand_deleted and units(conn, isin) > before[isin]:
            assert name in listed, (seed, name)
    assert listed <= hand_deleted
