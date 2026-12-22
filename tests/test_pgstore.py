"""The Postgres store (pgstore.py, db.py) against a real database.

Skipped unless ``GEXDASH_TEST_DATABASE_URL`` names one, for example the one
``docker compose up -d db`` starts::

    GEXDASH_TEST_DATABASE_URL=postgresql://gexdash:gexdash@127.0.0.1:5433/gexdash pytest tests/test_pgstore.py

Each test gets a schema of its own, dropped afterwards, so the database's
own tables are never touched. The SQLite store is the reference: whatever it
returns, the Postgres one must return too.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

import numpy as np
import pytest

from gexdash import db, gamma, instruments, studies
from gexdash.providers.mock import MockProvider
from gexdash.store import ChainStore

URL = os.environ.get("GEXDASH_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="GEXDASH_TEST_DATABASE_URL is not set")


@pytest.fixture
def pg_url():
    """A URL whose connections use a fresh schema; the schema is dropped after."""
    import psycopg

    schema = f"t_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
    sep = "&" if "?" in URL else "?"
    yield f"{URL}{sep}options={quote(f'-csearch_path={schema}')}"
    db.reset()
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute(f'DROP SCHEMA "{schema}" CASCADE')


@pytest.fixture
def pg(pg_url):
    from gexdash.pgstore import PgStore

    store = PgStore(pg_url)
    yield store
    store.close()


@pytest.fixture
def lite(tmp_path):
    store = ChainStore(tmp_path / "ref.db")
    yield store
    store.close()


def chain(key="SPX", at=datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)):
    c = MockProvider().get_chain(instruments.get(key), max_dte=30)
    c.asof = at
    c.oi_asof = date(2026, 12, 17)
    c.meta = {"source": "test", "nested": {"a": [1, 2]}}
    return c


ARRAYS = ("strike", "expiry", "right", "iv", "open_interest", "volume")


def same_chain(a, b):
    assert a.instrument.key == b.instrument.key and a.spot == b.spot
    assert a.asof == b.asof and a.oi_asof == b.oi_asof and a.meta == b.meta
    for name in ARRAYS:
        np.testing.assert_array_equal(getattr(a, name), getattr(b, name), err_msg=name)
    for name in ("provider_delta", "provider_gamma"):
        x, y = getattr(a, name), getattr(b, name)
        assert (x is None) == (y is None), name
        if x is not None:
            np.testing.assert_array_equal(x, y, err_msg=name)


# ------------------------------------------------------------------ schema


def test_migrations_apply_once(pg):
    assert pg.migrate() == []
    with pg.pool.connection() as conn:
        tables = {r[0] for r in conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()")}
    assert {"chain_snapshot", "chain_contract", "daily_open_interest", "gamma_daily", "breadth_sample",
            "pbar", "study", "gamma_import", "gamma_import_day", "app_meta", "schema_migration"} <= tables
    h = pg.health()
    assert h["ok"] and h["backend"] == "postgres" and h["schema_version"] == 1 and "***" in h["url"]


# ------------------------------------------------------------------ chains


def test_a_chain_comes_back_exactly_as_sqlite_returns_it(pg, lite):
    c = chain()
    c.provider_delta = np.linspace(-1, 1, len(c))
    pg.save(c, "mock")
    lite.save(c, "mock")
    same_chain(pg.load("SPX"), lite.load("SPX"))
    same_chain(pg.load("SPX", date(2026, 12, 18)), c)
    assert pg.snapshot_index("SPX") == lite.snapshot_index("SPX")
    assert pg.snapshot_days("SPX") == lite.snapshot_days("SPX") == [date(2026, 12, 18)]
    assert pg.instruments() == ["SPX"] and pg.load("NDX") is None


def test_the_open_interest_is_queryable_by_strike(pg):
    c = chain()
    pg.save(c, "mock")
    with pg.pool.connection() as conn:
        n, total, calls = conn.execute(
            "SELECT count(*), sum(open_interest), count(*) FILTER (WHERE option_right = 'C') "
            "FROM daily_open_interest WHERE instrument = 'SPX' AND snapshot_day = '2026-12-18'").fetchone()
    assert n == len(c) and total == pytest.approx(float(c.open_interest.sum()))
    assert calls == int((c.right > 0).sum())


def test_a_loaded_chain_can_be_changed_without_changing_the_next(pg):
    pg.save(chain(), "mock")
    first = pg.load("SPX")
    first.meta["stale"] = True
    first.meta["nested"]["a"].append(3)
    again = pg.load("SPX")
    assert "stale" not in again.meta and again.meta["nested"]["a"] == [1, 2]


def test_saving_the_same_day_again_replaces_it(pg):
    pg.save(chain(), "mock")
    later = chain(at=datetime(2026, 12, 18, 19, 0, tzinfo=timezone.utc))
    later.open_interest = later.open_interest * 2
    pg.save(later, "mock")
    got = pg.load("SPX")
    assert got.asof == later.asof
    np.testing.assert_array_equal(got.open_interest, later.open_interest)
    with pg.pool.connection() as conn:
        assert conn.execute("SELECT count(*) FROM chain_snapshot").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM chain_contract").fetchone()[0] == len(later)


def test_a_chain_after_the_close_is_filed_under_the_next_day(pg, lite):
    for store in (pg, lite):
        store.save(chain(at=datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)), "mock")
        store.save(chain(at=datetime(2026, 12, 18, 22, 0, tzinfo=timezone.utc)), "mock")   # 17:00 ET
    assert pg.snapshot_days("SPX") == lite.snapshot_days("SPX") == [date(2026, 12, 19), date(2026, 12, 18)]


def test_the_usable_fallback_skips_a_chain_without_open_interest(pg):
    pg.save(chain(at=datetime(2026, 12, 17, 15, 0, tzinfo=timezone.utc)), "mock")
    empty = chain(at=datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc))
    empty.open_interest = np.zeros(len(empty))
    pg.save(empty, "mock")
    assert pg.load("SPX").asof.day == 18
    assert pg.load_usable("SPX").asof.day == 17
    assert pg.load_usable("SPX", max_lookback=1) is None


def test_gamma_history_is_computed_once_and_matches_sqlite(pg, lite):
    for store in (pg, lite):
        for day in (16, 17):
            store.save(chain("SPX", datetime(2026, 12, day, 20, 0, tzinfo=timezone.utc)), "schwab")
    a, b = gamma.recorded(pg, "SPX"), gamma.recorded(lite, "SPX")
    assert [r["session"] for r in a] == [r["session"] for r in b] == ["2026-12-16", "2026-12-17"]
    assert [r["gex"] for r in a] == pytest.approx([r["gex"] for r in b])
    assert set(pg.gamma_rows("SPX")) == {date(2026, 12, 16), date(2026, 12, 17)}
    assert gamma.recorded(pg, "SPX") == a          # served from gamma_daily the second time


# ----------------------------------------------------------------- breadth


def test_breadth_samples_round_trip(pg, lite):
    at = datetime(2026, 12, 18, 15, 31, 42, tzinfo=timezone.utc)
    for store in (pg, lite):
        store.save_breadth("NYSE", 1800, 1100, 700, when=at)
        store.save_breadth("NYSE", 1810, 1090, 720, when=at + timedelta(seconds=5))   # same minute
        store.save_breadth("NYSE", 1700, 1200, 500, when=at + timedelta(minutes=1))
    assert pg.breadth_history("NYSE") == lite.breadth_history("NYSE")
    assert [r["net"] for r in pg.breadth_history("NYSE")] == [720, 500]


# ------------------------------------------------------------------ p-bars


def pbar(time="2026-12-17T13:10:00", status="open", **kw):
    return {"side": "down", "time": time, "tip": 638.461, "ref": 650.92, "move": -12.459, "status": status,
            "days": 2, "end_time": None, "opp": 663.6, "opp_time": None, "chance": 22.4, "chance_4h": 0.6,
            "opp_chance_4h": 0.5, "chance_4h_start": 3.1, **kw}


def test_pbars_are_kept_brought_up_to_date_and_withdrawn_like_sqlite(pg, lite):
    t0 = datetime(2026, 12, 21, 1, 0, tzinfo=timezone.utc)
    for store in (pg, lite):
        store.save_pbars("QQQ", "eth", [pbar(), pbar("2026-12-18T09:00:00")], price=674.01,
                         since="2026-12-10T00:00:00", seen_at=t0)
        store.save_pbars("QQQ", "eth", [pbar(chance=25.0)], price=675.0,
                         since="2026-12-10T00:00:00", seen_at=t0 + timedelta(minutes=3))
    a, b = pg.pbar_history("QQQ"), lite.pbar_history("QQQ")
    assert a == b
    newest, older = a
    assert (newest["time"], newest["status"]) == ("2026-12-18T09:00:00", "withdrawn")
    assert (older["chance"], older["price"], older["status"]) == (25.0, 675.0, "open")
    assert older["first_seen"] == t0.isoformat() and older["last_seen"] == (t0 + timedelta(minutes=3)).isoformat()
    assert pg.pbar_history(status="open") == [older]
    assert pg.pbar_history("QQQ", since="2026-12-18T00:00:00") == [newest]


def test_a_pbar_found_before_the_window_is_not_withdrawn(pg):
    pg.save_pbars("QQQ", "eth", [pbar("2026-12-01T13:10:00")], price=1.0, since="2026-11-20T00:00:00")
    pg.save_pbars("QQQ", "eth", [], price=1.0, since="2026-12-10T00:00:00")
    assert pg.pbar_history("QQQ")[0]["status"] == "open"


# ------------------------------------------- studies and gamma imports


def test_studies_and_gamma_imports_live_in_postgres_when_it_is_configured(pg_url, monkeypatch, tmp_path):
    monkeypatch.setenv(db.URL_ENV, pg_url)
    made = studies.create({"name": "Mine", "script": "plot x = close;"})
    assert [s["name"] for s in studies.list_studies()] == ["Mine"]
    assert not studies.studies_path().exists(), "no JSON file beside the database"

    csv = "date,gex,price\n2026-12-16,1.5e9,6800\n2026-12-17,-2e8,6750\n"
    gamma.save_import("SPX", csv)
    assert gamma.load_import("SPX") == gamma.parse_csv(csv)
    assert not gamma.import_path("SPX").exists()
    studies.delete(made["id"])
    assert studies.list_studies() == []


# ------------------------------------------------------------ local import


def local_home(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    lite = ChainStore(home / "chains.db")
    for day in (16, 17):
        lite.save(chain("SPX", datetime(2026, 12, day, 20, 0, tzinfo=timezone.utc)), "schwab")
    lite.save(chain("QQQ", datetime(2026, 12, 17, 20, 0, tzinfo=timezone.utc)), "schwab")
    gamma.recorded(lite, "SPX")
    lite.save_breadth("NYSE", 1800, 1100, 700, when=datetime(2026, 12, 18, 15, 31, tzinfo=timezone.utc))
    lite.save_pbars("QQQ", "eth", [pbar()], price=674.01, since=None,
                    seen_at=datetime(2026, 12, 21, 1, 0, tzinfo=timezone.utc))
    lite.close()
    (home / "studies.json").write_text(json.dumps({"studies": [
        {"id": "s1", "name": "Mine", "script": "plot x = close;", "inputs": {}, "enabled": True}]}))
    (home / "gamma").mkdir()
    (home / "gamma" / "SPX.csv").write_text("date,gex\n2026-12-16,1.5e9\n2026-12-17,-2e8\n")
    return home


def test_a_local_install_is_copied_in_once_and_left_as_it_was(pg, tmp_path):
    home = local_home(tmp_path)
    before = {p.name: p.stat().st_mtime_ns for p in home.rglob("*") if p.is_file()}
    got = db.import_local(pg, home)
    assert got["errors"] == []
    assert (got["chains"], got["gamma_days"], got["breadth"], got["pbars"], got["studies"], got["gamma_imports"]) \
        == (3, 2, 1, 1, 1, ["SPX"])
    assert {p.name: p.stat().st_mtime_ns for p in home.rglob("*") if p.is_file()} == before

    ref = ChainStore(home / "chains.db", readonly=True)
    same_chain(pg.load("SPX", date(2026, 12, 16)), ref.load("SPX", date(2026, 12, 16)))
    assert pg.snapshot_index("QQQ") == ref.snapshot_index("QQQ")
    assert pg.pbar_history() == ref.pbar_history()
    assert gamma.recorded(pg, "SPX") == gamma.recorded(ref, "SPX")
    ref.close()

    again = db.import_local(pg, home)
    assert (again["chains"], again["gamma_days"], again["breadth"], again["pbars"], again["studies"],
            again["gamma_imports"]) == (0, 0, 1, 0, 0, [])


def test_the_first_start_copies_a_local_install_and_later_ones_do_not(pg_url, monkeypatch, tmp_path):
    home = local_home(tmp_path)
    monkeypatch.setenv("GEXDASH_HOME", str(home))
    monkeypatch.setenv(db.URL_ENV, pg_url)
    first = db.ensure_ready()
    assert first["chains"] == 3
    assert db.pg_store().get_meta(db.IMPORT_KEY)["chains"] == 3
    assert db.ensure_ready() is None


# ------------------------------------------------------------------ server


def test_the_server_runs_on_postgres(pg_url, monkeypatch):
    from fastapi.testclient import TestClient

    from gexdash.server import app, set_provider
    from gexdash.store import CachedProvider

    monkeypatch.setenv(db.URL_ENV, pg_url)
    set_provider(CachedProvider(MockProvider(), db.open_store()))
    with TestClient(app) as client:
        health = client.get("/api/health").json()
        assert health["ok"] and health["database"]["backend"] == "postgres"
        assert client.get("/api/exposure?symbol=SPX").status_code == 200
        assert db.pg_store().snapshot_days("SPX"), "the chain was stored in Postgres"
        assert client.get("/api/exposure?symbol=SPX").json()["from_cache"]
