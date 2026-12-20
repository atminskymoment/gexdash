"""The daily chain saver: what is due and when, what it refuses to overwrite,
and that the server runs it."""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pytest
from fastapi.testclient import TestClient

from gexdash import autosave, instruments, server
from gexdash.autosave import ChainSaver, saved_at, slot, symbols
from gexdash.chain import build_chain
from gexdash.server import app, set_provider
from gexdash.sessions import EXCHANGE_TZ
from gexdash.store import CachedProvider, ChainStore

ALL = ["SPX", "SPY", "NDX", "QQQ"]


def et(day: int, hour: int, minute: int = 0) -> datetime:
    """December 2026 in exchange time: the 21st is a Monday."""
    return datetime(2026, 12, day, hour, minute, tzinfo=EXCHANGE_TZ)


def chain(key: str, at: datetime, *, oi: float = 100, first: date | None = None):
    """Two expiries from ``first`` (default the day of ``at``)."""
    first = first or at.astimezone(EXCHANGE_TZ).date()
    rows = [{"strike": k, "expiry": datetime(d.year, d.month, d.day, 21, 0), "right": r, "iv": 0.2, "open_interest": oi, "volume": 1}
            for d in (first, first + timedelta(days=1)) for k in (95, 100, 105) for r in ("C", "P")]
    return build_chain(instruments.resolve(key), 100.0, rows, asof=at.astimezone(timezone.utc), oi_asof=first)


class Feed:
    """A live provider. ``now`` is when its chains are fetched."""

    name = "schwab"

    def __init__(self):
        self.now, self.asked, self.down, self.kw = None, [], set(), {}

    def get_chain(self, inst, *, max_dte=None):
        self.asked.append(inst.key)
        assert max_dte == 60, "the window every other fetch uses"
        if inst.key in self.down:
            raise RuntimeError("no such chain")
        return chain(inst.key, self.now, **self.kw)


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.delenv("GEXDASH_SAVE_CHAINS", raising=False)
    feed = Feed()
    provider, saver = CachedProvider(feed, ChainStore(tmp_path / "c.db")), ChainSaver()

    def run(at: datetime):
        feed.now, feed.asked = at, []
        return saver.run(provider, at)
    return feed, provider, run


@pytest.mark.parametrize("now, want", [
    (et(21, 9, 34), None), (et(21, 9, 35), et(21, 9, 35)), (et(21, 15, 19), et(21, 9, 35)),
    (et(21, 15, 20), et(21, 15, 20)), (et(21, 15, 59), et(21, 15, 20)), (et(21, 16, 0), None),
    (et(20, 12, 0), None), (et(19, 12, 0), None),                    # the weekend
    (datetime(2026, 12, 21, 20, 30, tzinfo=timezone.utc), et(21, 15, 20)),
])
def test_the_save_times(now, want):
    assert slot(now) == want


def test_each_chain_is_saved_twice_a_day_and_the_afternoon_one_is_kept(desk):
    feed, provider, run = desk
    assert run(et(21, 9, 36)) == ALL
    assert run(et(21, 9, 37)) == [] and feed.asked == [], "nothing more is due"
    assert run(et(21, 15, 21)) == ALL and run(et(21, 15, 22)) == []
    assert provider.store.snapshot_days("SPX") == [date(2026, 12, 21)]
    assert saved_at(provider.store, "SPX", date(2026, 12, 21)) == et(21, 15, 21)


def test_a_late_start_catches_up_and_a_recent_fetch_counts(desk):
    feed, provider, run = desk
    provider.store.save(chain("SPY", et(21, 10, 0)), "schwab")
    assert run(et(21, 11, 30)) == ["SPX", "NDX", "QQQ"]


def test_a_failure_waits_and_does_not_cost_the_others(desk):
    feed, provider, run = desk
    feed.down = {"SPX"}
    assert run(et(21, 9, 40)) == ["SPY", "NDX", "QQQ"]
    assert run(et(21, 9, 44)) == [] and feed.asked == []
    feed.down = set()
    assert run(et(21, 9, 45)) == ["SPX"]


def test_a_chain_without_open_interest_is_not_saved(desk):
    feed, provider, run = desk
    feed.kw = {"oi": 0}
    assert run(et(21, 9, 40)) == [] and provider.store.snapshot_days("SPX") == []


def test_after_an_early_close_the_morning_chain_is_kept(desk):
    feed, provider, run = desk
    run(et(24, 9, 40))
    feed.kw = {"first": date(2026, 12, 25)}                          # the 24th's options are gone by 15:20
    assert run(et(24, 15, 20)) == [] and len(feed.asked) == 4
    assert provider.store.load("SPX").asof == et(24, 9, 40)
    assert run(et(24, 15, 30)) == [] and feed.asked == []


def test_the_mock_provider_and_off_save_nothing(desk, monkeypatch):
    feed, provider, run = desk
    provider.name = "mock"
    assert run(et(21, 9, 40)) == [] and feed.asked == []
    provider.name = "schwab"
    monkeypatch.setenv("GEXDASH_SAVE_CHAINS", "off")
    assert run(et(21, 9, 40)) == [] and symbols() == ()
    monkeypatch.setenv("GEXDASH_SAVE_CHAINS", " nvda, SPY ,spy")
    assert symbols() == ("NVDA", "SPY")


# ------------------------------------------------- what the store keeps


def test_an_evening_fetch_does_not_replace_the_days_chain(tmp_path):
    """Both fetches fall on one UTC date. The evening one has lost the day's
    expiry, which is the one tomorrow's charm check needs."""
    store = ChainStore(tmp_path / "c.db")
    store.save(chain("SPX", et(21, 15, 20)), "schwab")
    store.save(chain("SPX", et(21, 17, 0), first=date(2026, 12, 22)), "schwab")
    assert store.load("SPX").asof == et(21, 17, 0), "the newest is still what the dashboard gets"
    assert saved_at(store, "SPX", date(2026, 12, 21)) == et(21, 15, 20)
    store.save(chain("SPX", et(21, 18, 0), first=date(2026, 12, 22)), "schwab")
    store.save(chain("SPX", et(22, 9, 40)), "schwab")
    assert store.snapshot_days("SPX") == [date(2026, 12, 22), date(2026, 12, 21)]
    assert store.load("SPX").asof == et(22, 9, 40)


def test_a_chain_saved_after_the_close_is_not_a_days_chain(tmp_path):
    store = ChainStore(tmp_path / "c.db")
    store.save(chain("SPX", et(21, 17, 0)), "schwab")
    assert saved_at(store, "SPX", date(2026, 12, 21)) is None


def test_the_playbook_finds_the_saved_chain(desk):
    feed, provider, run = desk
    run(et(18, 15, 20))                                              # Friday
    provider.store.save(chain("SPX", et(18, 17, 0), first=date(2026, 12, 21)), "schwab")
    provider.store.save(chain("SPX", et(20, 11, 0), first=date(2026, 12, 21)), "schwab")     # and on Sunday
    old = server._saved_chains(provider, instruments.resolve("SPX"))(date(2026, 12, 18))
    assert old.asof == et(18, 15, 20)
    assert np.datetime64("2026-12-18T21:00:00") in old.expiry


# ------------------------------------------------------------- the server


def test_the_server_saves_in_the_background_and_survives_an_error(desk, monkeypatch):
    feed, provider, _ = desk
    feed.now = et(21, 9, 40)
    calls = []

    class Saver(ChainSaver):
        def run(self, provider, now=None):
            calls.append(1)
            if len(calls) == 1:
                raise OSError("disk full")
            return super().run(provider, et(21, 9, 40))

    monkeypatch.setattr(server, "_AUTOSAVE_SECONDS", 0.01)
    monkeypatch.setattr(server, "_saver", Saver())
    monkeypatch.setattr(autosave, "slot", lambda now: et(21, 9, 35))
    set_provider(provider)
    with TestClient(app):
        deadline = time.monotonic() + 10
        while not provider.store.snapshot_days("QQQ") and time.monotonic() < deadline:
            time.sleep(0.01)
    assert all(provider.store.snapshot_days(k) for k in ALL)
    stopped = len(calls)
    time.sleep(0.05)
    assert len(calls) == stopped, "it ends with the server"
