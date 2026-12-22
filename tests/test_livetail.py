"""After the close: bars past the feed's end, and time-of-day shading.

Schwab's /pricehistory serves the current day only from 07:00 ET, filling in
20:00-07:00 later, and it sent the latest day twice. Its quotes do carry the
overnight trades, in their ``extended`` block. These tests pin what gexdash
does about each -- the Chart view's quote-built bars and the Terminal's spot
-- and the ``hours`` runs the Chart view shades.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
from fastapi.testclient import TestClient

from gexdash import instruments, livetail
from gexdash.bars import build_bars
from gexdash.providers.base import ProviderError
from gexdash.providers.mock import MockProvider
from gexdash.providers.schwab import SchwabProvider
from gexdash.server import app, set_provider
from gexdash.store import CachedProvider, ChainStore
from gexdash.technicals import ET, compute, hours_phase, hours_runs

QQQ = instruments.get("QQQ")
MS = 1000


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * MS)


def _et(*args) -> datetime:
    return datetime(*args, tzinfo=ET)


def _five_minute_bars(start: datetime, count: int, price: float = 600.0, minutes: int = 5, inst=QQQ):
    rows = [{"time": (start + timedelta(minutes=minutes * i)).astimezone(timezone.utc),
             "open": price, "high": price + 0.5, "low": price - 0.5, "close": price, "volume": 100}
            for i in range(count)]
    return build_bars(inst, rows, interval_minutes=minutes)


# ----------------------------------------------------------------------
# build_bars: one bar per timestamp
# ----------------------------------------------------------------------


def test_a_repeated_bar_is_kept_once_and_the_later_copy_wins():
    """Schwab sent Monday 07:00-19:55 twice, the second run with late prints
    counted. Drawn as sent, every bar of the day appeared twice."""
    t0 = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
    first = [{"time": t0 + timedelta(minutes=5 * i), "open": 1, "high": 2, "low": 0.5, "close": 1.5,
              "volume": 100} for i in range(3)]
    second = [{**r, "low": 0.25, "volume": 101} for r in first]
    bars = build_bars(QQQ, first + second)
    assert len(bars) == 3
    assert bars.low.tolist() == [0.25] * 3 and bars.volume.tolist() == [101] * 3
    assert (np.diff(bars.time).astype(int) > 0).all()


# ----------------------------------------------------------------------
# Schwab: the latest trade, overnight included
# ----------------------------------------------------------------------


def _quotes(quote_trade, extended_trade):
    p = SchwabProvider.__new__(SchwabProvider)
    node = {"quote": {"lastPrice": quote_trade[0], "tradeTime": quote_trade[1]},
            "extended": {"lastPrice": extended_trade[0], "tradeTime": extended_trade[1]}}
    p._get = lambda path, params: {"QQQ": node}
    return p


def test_last_trade_takes_the_overnight_block_when_it_traded_last():
    """Shape of the live answer on 2026-12-22 at 03:07 ET: ``quote`` stopped
    at 19:59:58, ``extended`` carried the overnight trade."""
    p = _quotes((677.15, _ms(_et(2026, 12, 21, 19, 59, 58))), (671.48, _ms(_et(2026, 12, 22, 3, 7, 48))))
    assert p.get_last_trade(QQQ) == (671.48, _ms(_et(2026, 12, 22, 3, 7, 48)))


def test_last_trade_takes_the_regular_quote_in_the_session():
    p = _quotes((680.0, _ms(_et(2026, 12, 22, 10, 0))), (671.48, _ms(_et(2026, 12, 22, 9, 29))))
    assert p.get_last_trade(QQQ) == (680.0, _ms(_et(2026, 12, 22, 10, 0)))


def test_last_trade_is_none_without_a_trade_and_refuses_an_implausible_one():
    assert _quotes((None, None), (None, 0)).get_last_trade(QQQ) is None
    with pytest.raises(ProviderError, match="plausible band"):
        _quotes((None, None), (5.0, _ms(_et(2026, 12, 22, 3)))).get_last_trade(QQQ)


def test_spot_follows_the_overnight_session_and_the_regular_quote_in_hours():
    """The Terminal's spot, and the exposure re-priced at it, come from
    ``get_spot``: overnight it is the ``extended`` block's trade."""
    night = _quotes((677.15, _ms(_et(2026, 12, 21, 19, 59, 58))), (671.48, _ms(_et(2026, 12, 22, 3, 7, 48))))
    assert night.get_spot(QQQ) == 671.48
    day = _quotes((680.0, _ms(_et(2026, 12, 22, 10, 0))), (671.48, _ms(_et(2026, 12, 22, 3, 59, 56))))
    assert day.get_spot(QQQ) == 680.0


def test_spot_without_a_trade_time_falls_back_to_the_quote_fields():
    p = SchwabProvider.__new__(SchwabProvider)
    p._get = lambda path, params: {"QQQ": {"quote": {"lastPrice": None, "mark": 675.5, "closePrice": 677.15}}}
    assert p.get_spot(QQQ) == 675.5
    p._get = lambda path, params: {"QQQ": {"quote": {"lastPrice": 676.0}}}
    assert p.get_spot(QQQ) == 676.0
    p._get = lambda path, params: {"QQQ": {"quote": {"lastPrice": 676.0, "tradeTime": 0},
                                           "extended": {"lastPrice": 5.0, "tradeTime": _ms(_et(2026, 12, 22, 3))}}}
    with pytest.raises(ProviderError, match="plausible band"):
        p.get_spot(QQQ)


# ----------------------------------------------------------------------
# The tape
# ----------------------------------------------------------------------


def test_tape_keeps_each_trade_once_in_order_and_forgets_old_ones():
    tape = livetail.Tape()
    now = _ms(_et(2026, 12, 22, 3, 0))
    tape.add("QQQ", now - 60_000, 670.0, now_ms=now)
    tape.add("QQQ", now - 60_000, 670.0, now_ms=now)       # the same trade, read again
    tape.add("QQQ", now - 120_000, 669.0, now_ms=now)      # older than the newest kept
    tape.add("QQQ", now, 671.0, now_ms=now)
    assert tape.trades("QQQ") == [(now - 60_000, 670.0), (now, 671.0)]
    later = now + (livetail.KEEP_SECONDS + 30) * MS
    tape.add("QQQ", later, 672.0, now_ms=later)
    assert tape.trades("QQQ") == [(later, 672.0)]


def test_tape_reads_a_symbol_at_most_every_few_seconds():
    tape = livetail.Tape()
    assert tape.due("QQQ", now=100.0)
    assert not tape.due("QQQ", now=100.0 + livetail.MIN_READ_SECONDS / 2)
    assert tape.due("SPY", now=101.0)
    assert tape.due("QQQ", now=100.0 + livetail.MIN_READ_SECONDS)


# ----------------------------------------------------------------------
# extend / live_indices
# ----------------------------------------------------------------------


def test_extend_builds_bars_only_where_the_feed_has_none():
    feed = _five_minute_bars(_et(2026, 12, 21, 19, 45), 3)          # 19:45, 19:50, 19:55
    trades = [
        (_ms(_et(2026, 12, 21, 19, 56)), 1.0),                       # inside the feed's 19:55 bar
        (_ms(_et(2026, 12, 21, 20, 1)), 670.0),
        (_ms(_et(2026, 12, 21, 20, 2)), 672.0),
        (_ms(_et(2026, 12, 21, 20, 3)), 669.0),
        (_ms(_et(2026, 12, 21, 20, 4, 30)), 671.0),
        (_ms(_et(2026, 12, 22, 3, 7)), 668.0),
    ]
    bars, added = livetail.extend(feed, trades)
    assert len(feed) == 3, "the cached feed series must not change"
    assert len(bars) == 5 and bars.meta["live_bars"] == 2
    assert bars.close[2] == 600.0, "the feed's bar wins over a trade inside it"
    assert [bars.open[3], bars.high[3], bars.low[3], bars.close[3], bars.volume[3]] == [670, 672, 669, 671, 0]
    assert bars.close[4] == 668.0
    et = [t.astype("datetime64[s]").astype(datetime).replace(tzinfo=timezone.utc).astimezone(ET) for t in added]
    assert [(t.hour, t.minute) for t in et] == [(20, 0), (3, 5)]


def test_extend_fills_a_gap_the_feed_left_and_is_a_no_op_without_trades():
    feed = _five_minute_bars(_et(2026, 12, 21, 19, 55), 1)
    later = _five_minute_bars(_et(2026, 12, 22, 4, 0), 2)
    both = build_bars(QQQ, [{"time": t.astype(datetime), "open": 1, "high": 1, "low": 1, "close": 1}
                            for t in np.r_[feed.time, later.time]], interval_minutes=5)
    bars, added = livetail.extend(both, [(_ms(_et(2026, 12, 22, 1, 12)), 669.0)])
    assert len(bars) == 4 and len(added) == 1 and bars.close[1] == 669.0
    same, none = livetail.extend(both, [])
    assert same is both and len(none) == 0


def test_live_indices_mark_the_coarser_bar_that_holds_an_added_one():
    times = ["2026-12-22T00:00:00", "2026-12-22T01:00:00", "2026-12-22T02:00:00"]
    added = np.array(["2026-12-22T01:30:00", "2026-12-22T02:55:00"], dtype="datetime64[s]")
    assert livetail.live_indices(times, added, 60) == [1, 2]
    assert livetail.live_indices(times, added, 5) == []
    assert livetail.live_indices(times, livetail.NONE, 60) == []


# ----------------------------------------------------------------------
# Time-of-day phases
# ----------------------------------------------------------------------


@pytest.mark.parametrize("hm, phase", [
    ((3, 55), "overnight"), ((4, 0), "pre"), ((9, 25), "pre"), ((9, 30), "rth"), ((15, 55), "rth"),
    ((16, 0), "post"), ((19, 55), "post"), ((20, 0), "overnight"), ((0, 0), "overnight"),
])
def test_hours_phase_by_the_et_clock(hm, phase):
    assert hours_phase(_et(2026, 12, 21, *hm)) == phase
    assert hours_phase(_et(2026, 7, 13, *hm)) == phase, "daylight saving changes nothing"


def test_hours_runs_skip_regular_hours_and_run_overnight_past_midnight():
    # Monday 15:00 ET to Tuesday 10:00 ET, hourly.
    start = _et(2026, 12, 21, 15, 0)
    times = np.array([(start + timedelta(hours=h)).astimezone(timezone.utc).replace(tzinfo=None)
                      for h in range(20)], dtype="datetime64[s]")
    runs = hours_runs(times)
    assert runs == [
        {"start": 1, "end": 5, "phase": "post"},          # 16:00-19:00
        {"start": 5, "end": 13, "phase": "overnight"},    # 20:00-03:00
        {"start": 13, "end": 19, "phase": "pre"},         # 04:00-09:00 (09:00 opens pre-market)
    ]


def test_compute_sends_hours_for_intraday_bars_only():
    bars = _five_minute_bars(_et(2026, 12, 21, 4, 0), 192)        # 04:00-19:55
    start = datetime(2026, 12, 21, 0, tzinfo=timezone.utc)
    d = compute(bars, display_start=start, interval="5m", session="eth")
    assert [(r["phase"], r["start"], r["end"]) for r in d["hours"]] == [("pre", 0, 66), ("post", 144, 192)]
    daily = _five_minute_bars(_et(2025, 1, 2, 0, 0), 300, minutes=1440)
    assert compute(daily, display_start=start - timedelta(days=200), interval="1D")["hours"] == []


# ----------------------------------------------------------------------
# /api/technicals
# ----------------------------------------------------------------------


class NightProvider(MockProvider):
    """Intraday bars of Monday as Schwab served them at 03:00 ET Tuesday
    (04:00-19:55 ET with extended hours, 09:30-15:55 without), and a last
    trade from the overnight session."""

    trade: tuple[float, int] | None = (668.25, _ms(_et(2026, 12, 21, 21, 2)))

    def get_price_history(self, instrument, **kw):
        plan = kw.get("plan")
        if plan is None or plan.frequency_type != "minute":
            return super().get_price_history(instrument, **kw)
        start, minutes = ((4, 0), 16 * 60) if plan.extended_hours else ((9, 30), 390)
        return _five_minute_bars(_et(2026, 12, 21, *start), minutes // plan.frequency, price=670.0,
                                 minutes=plan.frequency, inst=instrument)

    def get_last_trade(self, instrument):
        return self.trade


@pytest.fixture
def client(tmp_path):
    set_provider(CachedProvider(NightProvider(), ChainStore(tmp_path / "t.db")))
    with TestClient(app) as c:
        yield c


def test_extended_hours_chart_carries_the_overnight_trade_and_says_so(client):
    rth = client.get("/api/technicals?symbol=QQQ&range=5D&interval=5m&session=rth").json()
    assert rth["available"] and rth["live_bars"] == [] and rth["hours"] == []
    assert rth["time"][-1] == "2026-12-21T20:55:00"

    # The regular-hours request above already put the trade on the tape.
    eth = client.get("/api/technicals?symbol=QQQ&range=5D&interval=5m&session=eth").json()
    assert eth["time"][-1] == "2026-12-22T02:00:00" and eth["close"][-1] == 668.25
    assert eth["live_bars"] == [len(eth["time"]) - 1]
    assert eth["volume"][-1] == 0
    assert eth["hours"][-1] == {"start": len(eth["time"]) - 1, "end": len(eth["time"]), "phase": "overnight"}
    assert any("last-trade quotes" in n and "The bar at 21:00 ET" in n for n in eth["notes"])
    # The overnight bar opens Tuesday's extended session.
    assert eth["session_labels"][-1] == "2026-12-22"


def test_coarser_bars_built_from_the_tape_are_marked(client):
    d = client.get("/api/technicals?symbol=QQQ&range=5D&interval=1h&session=eth").json()
    assert d["available"] and d["time"][-1] == "2026-12-22T02:00:00"
    assert d["live_bars"] == [len(d["time"]) - 1]


def test_futures_and_daily_charts_take_nothing_from_the_tape(client):
    for url in ("/api/technicals?symbol=QQQ&range=1Y&interval=1D",
                "/api/technicals?symbol=ES&range=5D&interval=5m"):
        d = client.get(url).json()
        assert d["available"] and d["live_bars"] == [], url
