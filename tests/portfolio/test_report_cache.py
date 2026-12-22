"""Derived report caching: reuse on unchanged data and invalidation on every input change."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from fastapi.testclient import TestClient

from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ledger.cache import LedgerCache
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name


def _setup(tmp_path: Path) -> tuple[Config, object]:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    now = "2026-12-20T00:00:00+00:00"
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES ('ABCDE1234F', 'Me', 1, ?)",
            (now,),
        )
        acc = conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, status, created_at) "
            "VALUES ('demat', 'Zerodha', 'Z1', 'ABCDE1234F', 'active', ?)",
            (now,),
        ).lastrowid
        inst = conn.execute(
            "INSERT INTO instruments (kind, isin, ticker, name) VALUES ('equity', 'INE009A01021', 'INFY', 'Infosys')"
        ).lastrowid
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, "
            "price, amount, fees, currency, source_kind, dedup_key, occurrence_index, detail, created_at) "
            "VALUES ('BUY', ?, ?, '2026-01-10', '10', '100', '1000', '0', 'INR', 'manual', 'k', 0, '{}', ?)",
            (acc, inst, now),
        )
        conn.execute(
            "INSERT INTO prices (instrument_id, as_of, source, price, currency) "
            "VALUES (?, '2026-12-18', 'nse_bhavcopy', '120', 'INR')",
            (inst,),
        )
    sess = create_session(conn, scope="full")
    conn.close()
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return cfg, client


def test_ledger_cache_derived_reuses_and_clears_on_ledger_write(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    now = "2026-12-20T00:00:00+00:00"
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES ('ABCDE1234F', 'Me', 1, ?)",
            (now,),
        )
    conn.close()
    cache = LedgerCache(cfg.db_path)
    calls: list[int] = []

    def compute() -> int:
        calls.append(1)
        return len(calls)

    try:
        ledger = cache.get()
        assert cache.derived(ledger, ("x", 1), compute) == 1
        assert cache.derived(ledger, ("x", 1), compute) == 1
        assert len(calls) == 1
        conn = connect_rw(cfg.db_path)
        with write_tx(conn):
            conn.execute("UPDATE pans SET label = 'Renamed' WHERE is_primary = 1")
        conn.close()
        fresh = cache.get()
        assert fresh is not ledger
        assert cache.derived(fresh, ("x", 1), compute) == 2
        assert len(calls) == 2
    finally:
        cache.close()


def test_ledger_fingerprint_sees_coverage_and_skipped_conflict_writes(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    now = "2026-12-20T00:00:00+00:00"
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES ('ABCDE1234F', 'Me', 1, ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO import_files (sha256, filename, parser_version, source_kind, imported_at, status) "
            "VALUES ('sha', 'f.csv', '1', 'zerodha_tradebook', ?, 'committed')",
            (now,),
        )
        conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, status, created_at) "
            "VALUES ('demat', 'Zerodha', 'Z1', 'ABCDE1234F', 'active', ?)",
            (now,),
        )
    conn.close()
    cache = LedgerCache(cfg.db_path)
    try:
        first = cache.get()
        conn = connect_rw(cfg.db_path)
        with write_tx(conn):
            conn.execute(
                "INSERT INTO import_file_coverage (import_file_id, account_id, coverage_start, coverage_end) "
                "VALUES (1, 1, '2026-01-01', '2026-01-31')"
            )
        conn.close()
        second = cache.get()
        assert second is not first
        conn = connect_rw(cfg.db_path)
        with write_tx(conn):
            conn.execute(
                "INSERT INTO skipped_conflicts (import_file_id, pan, account_kind, account_institution, "
                "account_external_id, incoming_fingerprint, ledger_fingerprint, created_at) "
                "VALUES (1, 'ABCDE1234F', 'demat', 'Zerodha', 'Z1', 'a', 'b', ?)",
                (now,),
            )
        conn.close()
        third = cache.get()
        assert third is not second
    finally:
        cache.close()


def test_overview_report_is_cached_until_relevant_inputs_change(
    tmp_path: Path, monkeypatch
) -> None:
    from chavanni.web.routes import portfolio as portfolio_routes

    cfg, client = _setup(tmp_path)
    original = portfolio_routes.compute_overview
    calls: list[str] = []

    def counted(*args, **kwargs):
        calls.append(str(kwargs.get("period")))
        return original(*args, **kwargs)

    monkeypatch.setattr(portfolio_routes, "compute_overview", counted)
    with client:
        first = client.get("/api/overview?period=ALL")
        second = client.get("/api/overview?period=ALL")
        assert first.status_code == second.status_code == 200
        assert first.json() == second.json()
        assert len(calls) == 1

        # A dismissed note is read by risk notes: it must invalidate without a ledger change.
        conn = connect_rw(cfg.db_path)
        with write_tx(conn):
            conn.execute(
                "INSERT INTO dismissed_notes (note_key, action, until_date, updated_at) "
                "VALUES ('score:test', 'dismiss', NULL, '2026-12-20T00:00:00+00:00')"
            )
        conn.close()
        assert client.get("/api/overview?period=ALL").status_code == 200
        assert len(calls) == 2

        # A ledger table write rebuilds the ledger and drops its cached reports.
        before_value = client.get("/api/overview?period=ALL").json()["net_worth"]
        conn = connect_rw(cfg.db_path)
        with write_tx(conn):
            conn.execute("UPDATE prices SET price = '150'")
        conn.close()
        changed = client.get("/api/overview?period=ALL").json()
        assert len(calls) == 3
        assert changed["net_worth"] != before_value


def test_data_health_report_is_cached_until_settings_runs_or_backups_change(
    tmp_path: Path, monkeypatch
) -> None:
    from chavanni.web.routes import portfolio as portfolio_routes

    cfg, client = _setup(tmp_path)
    original = portfolio_routes.build_data_health
    calls: list[int] = []

    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(portfolio_routes, "build_data_health", counted)
    with client:
        assert client.get("/api/data-health").status_code == 200
        assert client.get("/api/data-health").status_code == 200
        assert len(calls) == 1

        conn = connect_rw(cfg.db_path)
        with write_tx(conn):
            conn.execute(
                "INSERT INTO app_settings (key, value, updated_at) VALUES ('staleness_nav_days', '5', '2026-12-20') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
            )
        conn.close()
        assert client.get("/api/data-health").status_code == 200
        assert len(calls) == 2

        conn = connect_rw(cfg.db_path)
        with write_tx(conn):
            conn.execute(
                "INSERT INTO job_runs (job_name, status, started_at, finished_at, summary) "
                "VALUES ('sync-nav', 'ok', '2026-12-20T00:00:00+00:00', '2026-12-20T00:00:00+00:00', '{}')"
            )
            conn.execute(
                "INSERT INTO price_feed_candidates (isin, ticker, name, trade_date, kind, source) "
                "VALUES ('INF000A05001', 'TEST', 'Test Fund', '2026-12-18', 'mutual_fund', 'feed')"
            )
        conn.close()
        assert client.get("/api/data-health").status_code == 200
        assert len(calls) == 3

        daily = cfg.backups_dir / "daily"
        daily.mkdir(parents=True, exist_ok=True)
        (daily / "chavanni-2026-12-20.db").write_bytes(b"not a database")
        assert client.get("/api/data-health").status_code == 200
        assert len(calls) == 4


def test_cached_overview_response_still_serializes_dates(tmp_path: Path) -> None:
    _cfg, client = _setup(tmp_path)
    with client:
        data = client.get("/api/overview?period=ALL").json()
        assert data["as_of"] == date.today().isoformat() or isinstance(data["as_of"], str)
        assert json.loads(json.dumps(data)) == data


def test_derived_skips_late_result_and_evicts_with_ledger(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES ('ABCDE1234F', 'Me', 1, '2026-12-20')"
        )
    conn.close()
    cache = LedgerCache(cfg.db_path)
    try:
        ledger = cache.get(date(2026, 12, 1))
        assert cache.derived(ledger, ("k",), lambda: 1) == 1

        # A changed key check means inputs moved while computing: do not store it.
        state = {"key": "a"}
        value = cache.derived(
            ledger,
            ("race",),
            lambda: state.update(key="b") or 7,
            key_check=lambda: ("race", state["key"]),
        )
        assert value == 7
        calls: list[int] = []
        assert cache.derived(ledger, ("race",), lambda: calls.append(1) or 8) == 8
        assert calls == [1]

        for day in (2, 3, 4, 5):
            cache.get(date(2026, 12, day))
        # The first ledger was evicted; its derived result is gone and misses do not store again.
        assert cache.derived(ledger, ("k",), lambda: 2) == 2
        assert cache.derived(ledger, ("k",), lambda: 3) == 3
    finally:
        cache.close()


def test_staleness_settings_invalidate_report_caches(
    tmp_path: Path, monkeypatch
) -> None:
    from chavanni.web.routes import analytics as analytics_routes
    from chavanni.web.routes import portfolio as portfolio_routes
    from chavanni.web.routes import tax as tax_routes

    cfg, client = _setup(tmp_path)
    counts = {"holdings": 0, "harvest": 0, "lt": 0}
    orig_holdings = portfolio_routes._holding_dto
    orig_harvest = tax_routes.tax_harvesting
    orig_lt = analytics_routes.compute_look_through

    def count_holdings(*args, **kwargs):
        counts["holdings"] += 1
        return orig_holdings(*args, **kwargs)

    def count_harvest(*args, **kwargs):
        counts["harvest"] += 1
        return orig_harvest(*args, **kwargs)

    def count_lt(*args, **kwargs):
        counts["lt"] += 1
        return orig_lt(*args, **kwargs)

    monkeypatch.setattr(portfolio_routes, "_holding_dto", count_holdings)
    monkeypatch.setattr(tax_routes, "tax_harvesting", count_harvest)
    monkeypatch.setattr(analytics_routes, "compute_look_through", count_lt)
    with client:
        pid = client.get("/api/meta").json()["pans"][0]["pan_id"]
        paths = (
            "/api/holdings",
            f"/api/gains/harvest?pan_id={pid}",
            "/api/analytics/look-through",
        )
        for path in paths:
            assert client.get(path).status_code == 200
            assert client.get(path).status_code == 200
        assert counts == {"holdings": 1, "harvest": 1, "lt": 1}

        conn = connect_rw(cfg.db_path)
        with write_tx(conn):
            conn.execute(
                "INSERT INTO app_settings (key, value, updated_at) VALUES ('staleness_nav_days', '5', '2026-12-20') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
            )
        conn.close()
        for path in paths:
            assert client.get(path).status_code == 200
        assert counts == {"holdings": 2, "harvest": 2, "lt": 2}


def test_data_health_candidate_rows_and_second_backup_changes_affect_cache(
    tmp_path: Path, monkeypatch
) -> None:
    from chavanni.core.analytics import data_health as data_health_mod
    from chavanni.web.routes import portfolio as portfolio_routes

    cfg, client = _setup(tmp_path)
    original = portfolio_routes.build_data_health
    calls: list[int] = []

    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(portfolio_routes, "build_data_health", counted)
    with client:
        assert client.get("/api/data-health").status_code == 200
        assert client.get("/api/data-health").status_code == 200
        assert len(calls) == 1

        # Adding a price-feed candidate hint on its own invalidates Data Health.
        conn = connect_rw(cfg.db_path)
        with write_tx(conn):
            conn.execute(
                "INSERT INTO price_feed_candidates (isin, ticker, name, trade_date, kind, source) "
                "VALUES ('INF000A05001', 'TEST', 'Test Fund', '2026-12-18', 'mutual_fund', 'feed')"
            )
        conn.close()
        assert client.get("/api/data-health").status_code == 200
        assert len(calls) == 2

        # A second backup marker change invalidates it too.
        second = tmp_path / "second-backups"
        second.mkdir()
        marker = second / ".chavanni-backup-folder"
        marker.write_text('{"installation_id":"one"}')
        conn = connect_rw(cfg.db_path)
        with write_tx(conn):
            conn.execute(
                "INSERT INTO app_settings (key, value, updated_at) VALUES ('backup_second_dir', ?, '2026-12-20') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(second),),
            )
        conn.close()
        assert client.get("/api/data-health").status_code == 200
        assert len(calls) == 3
        marker.write_text('{"installation_id":"two"}')
        assert client.get("/api/data-health").status_code == 200
        assert len(calls) == 4
        # Read-only access to the second backup folder changes the stamp too.
        conn = connect_rw(cfg.db_path)
        try:
            before = data_health_mod.backup_state_stamp(conn, cfg)
            monkeypatch.setattr(data_health_mod.os, "access", lambda _path, _mode: False)
            assert data_health_mod.backup_state_stamp(conn, cfg) != before
        finally:
            conn.close()


def test_route_cache_skips_result_when_settings_change_mid_build(
    tmp_path: Path, monkeypatch
) -> None:
    from chavanni.web.routes import portfolio as portfolio_routes

    cfg, client = _setup(tmp_path)
    original = portfolio_routes._holding_dto
    calls: list[int] = []
    changed = False

    def mutate_once(*args, **kwargs):
        nonlocal changed
        if not changed:
            changed = True
            conn = connect_rw(cfg.db_path)
            with write_tx(conn):
                conn.execute(
                    "INSERT INTO app_settings (key, value, updated_at) VALUES ('staleness_nav_days', '9', '2026-12-20') "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
                )
            conn.close()
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(portfolio_routes, "_holding_dto", mutate_once)
    with client:
        assert client.get("/api/holdings").status_code == 200
        assert len(calls) == 1
        # The first result saw a mid-build settings change, so it was not cached.
        assert client.get("/api/holdings").status_code == 200
        assert len(calls) == 2
        assert client.get("/api/holdings").status_code == 200
        assert len(calls) == 2


def test_replay_lots_runs_once_per_ledger_snapshot_across_holdings_routes(
    tmp_path: Path, monkeypatch
) -> None:
    from chavanni.core.ledger import cache as ledger_cache_module

    cfg, client = _setup(tmp_path)
    original = ledger_cache_module.replay_lots
    calls: list[int] = []

    def counted(ledger, *args, **kwargs):
        calls.append(id(ledger))
        return original(ledger, *args, **kwargs)

    # Count cache misses of the shared replay across every report route that accepts it.
    monkeypatch.setattr(ledger_cache_module, "replay_lots", counted)
    with client:
        pid = client.get("/api/meta").json()["pans"][0]["pan_id"]
        for path in (
            "/api/holdings",
            "/api/lots",
            "/api/holdings/summary",
            "/api/holdings?bucket=stocks",
            "/api/overview?period=ALL",
            f"/api/gains?pan_id={pid}",
            f"/api/tax-pack.zip?pan_id={pid}",
            "/api/analytics/look-through",
            "/api/data-health",
            "/api/holdings",
            "/api/lots",
        ):
            assert client.get(path).status_code == 200, path
        assert len(calls) == 1

        # A ledger write invalidates the snapshot and its cached replay.
        conn = connect_rw(cfg.db_path)
        with write_tx(conn):
            conn.execute("UPDATE prices SET price = '130'")
        conn.close()
        assert client.get("/api/holdings").status_code == 200
        assert len(calls) == 2


def test_ledger_version_changes_only_when_ledger_inputs_change(tmp_path: Path) -> None:
    cfg, client = _setup(tmp_path)
    with client:
        first = client.get("/api/data-mode").json()
        assert first["ledger_version"]
        assert client.get("/api/data-mode").json()["ledger_version"] == first["ledger_version"]

        conn = connect_rw(cfg.db_path)
        with write_tx(conn):
            conn.execute(
                "INSERT INTO job_runs (job_name, status, started_at, finished_at, summary) "
                "VALUES ('unrelated', 'ok', '2026-12-20T00:00:00+00:00', "
                "'2026-12-20T00:00:00+00:00', '{}')"
            )
        conn.close()
        assert client.get("/api/data-mode").json()["ledger_version"] == first["ledger_version"]

        conn = connect_rw(cfg.db_path)
        with write_tx(conn):
            conn.execute("UPDATE prices SET price = '150'")
        conn.close()
        changed = client.get("/api/data-mode").json()["ledger_version"]
        assert changed and changed != first["ledger_version"]


def test_derived_singleflight_shares_concurrent_computation(
    tmp_path: Path, monkeypatch
) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from chavanni.core.ledger import cache as cache_module

    waiter_entered = threading.Event()

    class ObservedEvent(threading.Event):
        def wait(self, timeout=None):
            waiter_entered.set()
            return super().wait(timeout)

    class ObservedInflight(cache_module._Inflight):
        def __init__(self, owner_thread):
            super().__init__(owner_thread)
            self.event = ObservedEvent()

    monkeypatch.setattr(cache_module, "_Inflight", ObservedInflight)
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES ('ABCDE1234F', 'Me', 1, '2026-12-20')"
        )
    conn.close()
    cache = LedgerCache(cfg.db_path)
    calls: list[int] = []
    started = threading.Event()
    release = threading.Event()

    def compute() -> int:
        calls.append(1)
        started.set()
        release.wait(timeout=5)
        return 42

    try:
        ledger = cache.get()
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(cache.derived, ledger, ("slow",), compute)
            assert started.wait(timeout=5)
            second = pool.submit(cache.derived, ledger, ("slow",), compute)
            assert waiter_entered.wait(timeout=5)
            release.set()
            assert first.result(timeout=5) == 42
            assert second.result(timeout=5) == 42
        assert len(calls) == 1
    finally:
        cache.close()


def test_derived_singleflight_propagates_failure_and_retries(
    tmp_path: Path, monkeypatch
) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from chavanni.core.ledger import cache as cache_module

    waiter_entered = threading.Event()

    class ObservedEvent(threading.Event):
        def wait(self, timeout=None):
            waiter_entered.set()
            return super().wait(timeout)

    class ObservedInflight(cache_module._Inflight):
        def __init__(self, owner_thread):
            super().__init__(owner_thread)
            self.event = ObservedEvent()

    monkeypatch.setattr(cache_module, "_Inflight", ObservedInflight)
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES ('ABCDE1234F', 'Me', 1, '2026-12-20')"
        )
    conn.close()
    cache = LedgerCache(cfg.db_path)
    calls: list[int] = []
    started = threading.Event()
    release = threading.Event()

    def flaky() -> int:
        calls.append(1)
        if len(calls) == 1:
            started.set()
            release.wait(timeout=5)
            raise RuntimeError("boom")
        return 99

    try:
        ledger = cache.get()
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(cache.derived, ledger, ("flaky",), flaky)
            assert started.wait(timeout=5)
            second = pool.submit(cache.derived, ledger, ("flaky",), flaky)
            assert waiter_entered.wait(timeout=5)
            release.set()
            for future in (first, second):
                try:
                    future.result(timeout=5)
                except RuntimeError as exc:
                    assert str(exc) == "boom"
                else:
                    raise AssertionError("expected RuntimeError")
        assert cache.derived(ledger, ("flaky",), flaky) == 99
        assert len(calls) == 2
    finally:
        cache.close()


def test_holdings_lots_and_summary_share_one_holdings_calculation(
    tmp_path: Path, monkeypatch
) -> None:
    from chavanni.web.routes import portfolio as portfolio_routes

    cfg, client = _setup(tmp_path)
    original = portfolio_routes.compute_holdings
    calls: list[int] = []

    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(portfolio_routes, "compute_holdings", counted)
    with client:
        holdings = client.get("/api/holdings").json()
        for path in (
            "/api/lots",
            "/api/holdings/summary",
            "/api/holdings",
            f"/api/holdings/{holdings[0]['instrument_id']}",
        ):
            assert client.get(path).status_code == 200
        assert len(calls) == 1

        # A ledger write invalidates the shared core entry as well.
        conn = connect_rw(cfg.db_path)
        with write_tx(conn):
            conn.execute("UPDATE prices SET price = '130'")
        conn.close()
        assert client.get("/api/holdings").status_code == 200
        assert len(calls) == 2


def test_holdings_and_summary_precompute_quality_inputs_once_per_scope(
    tmp_path: Path, monkeypatch
) -> None:
    from chavanni.web.routes import portfolio as portfolio_routes

    cfg, client = _setup(tmp_path)
    conn = connect_rw(cfg.db_path)
    now = "2026-12-20T00:00:00+00:00"
    with write_tx(conn):
        acc = conn.execute("SELECT id FROM accounts LIMIT 1").fetchone()[0]
        inst = conn.execute(
            "INSERT INTO instruments (kind, isin, ticker, name) "
            "VALUES ('equity', 'INE009A01022', 'TCS', 'TCS')"
        ).lastrowid
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, "
            "price, amount, fees, currency, source_kind, dedup_key, occurrence_index, detail, created_at) "
            "VALUES ('BUY', ?, ?, '2026-01-10', '5', '200', '1000', '0', 'INR', 'manual', 'k2', 0, '{}', ?)",
            (acc, inst, now),
        )
        conn.execute(
            "INSERT INTO prices (instrument_id, as_of, source, price, currency) "
            "VALUES (?, '2026-12-18', 'nse_bhavcopy', '220', 'INR')",
            (inst,),
        )
    conn.close()
    original = portfolio_routes.event_reason_breakdowns
    calls: list[int] = []

    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(portfolio_routes, "event_reason_breakdowns", counted)
    with client:
        assert client.get("/api/holdings").status_code == 200
        assert len(calls) == 1
        calls.clear()
        assert client.get("/api/holdings/summary").status_code == 200
        assert len(calls) == 1


def test_unmatched_sales_reuses_the_cached_replay(tmp_path: Path, monkeypatch) -> None:
    from chavanni.web.routes import portfolio as portfolio_routes

    _cfg, client = _setup(tmp_path)
    original = portfolio_routes.compute_unmatched_sales
    replays: list[object] = []

    def counted(ledger, replay=None, **kwargs):
        replays.append(replay)
        return original(ledger, replay, **kwargs)

    monkeypatch.setattr(portfolio_routes, "compute_unmatched_sales", counted)
    with client:
        assert client.get("/api/unmatched-sales").status_code == 200
        assert len(replays) == 1
        assert replays[0] is not None
