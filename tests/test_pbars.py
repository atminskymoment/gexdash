"""P-bars: found where the rules say, closed on the right day, placed on the
right bar of any chart, and drawn by static/pbars.js (under node)."""

from __future__ import annotations

import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from gexdash import pbars
from gexdash.bars import PriceBars
from gexdash.providers.mock import MockProvider
from gexdash.server import app, set_provider
from gexdash.store import CachedProvider, ChainStore

STATIC = Path(__file__).resolve().parents[1] / "gexdash" / "static"
NODE = shutil.which("node")
DAY = 288                                    # 5-minute bars in a 24-hour session
START = datetime(2026, 1, 5, 1, 0, tzinfo=timezone.utc)      # Sunday 20:00 ET: Monday's session
LATER = datetime(2030, 1, 1, tzinfo=timezone.utc)


def series(days: int, *wicks, **bodies) -> PriceBars:
    """``days`` quiet weekday sessions near 100, stepping 0.02 a bar, with
    ``wicks`` as (bar, side, size). ``bodies["at"]``: {bar: (high, low)}."""
    n = days * DAY
    t = [START + timedelta(days=d + 2 * (d // 5), minutes=5 * k) for d in range(days) for k in range(DAY)]
    c = 100 + 0.02 * (np.arange(n) % 2)
    o = np.r_[c[0], c[:-1]]
    h, l = np.maximum(o, c), np.minimum(o, c)
    for i, side, size in wicks:
        if side > 0:
            h[i] += size
        else:
            l[i] -= size
    for i, (hi, lo) in bodies.get("at", {}).items():
        h[i], l[i] = max(h[i], hi), min(l[i], lo)
    stamps = np.array([x.replace(tzinfo=None) for x in t], dtype="datetime64[s]")
    return PriceBars(None, 5, stamps, o, h, l, c, np.ones(n))


def find(bars, **kw):
    return pbars.find(bars, shift_hours=4, now=kw.pop("now", LATER), **kw)["items"]


def test_an_isolated_wick_is_open_with_its_target_move_and_trading_days():
    (p,) = find(series(4, (100, 1, 1.0)))
    assert (p["side"], p["status"], p["days"], p["end_time"]) == ("up", "open", 3, None)
    assert p["tip"] == pytest.approx(101.02) and p["move"] == pytest.approx(p["tip"] - p["ref"])
    assert 1 <= p["chance"] <= 99
    (q,) = find(series(4, (100, -1, 1.0)))
    assert q["side"] == "down" and q["move"] < 0


@pytest.mark.parametrize("why, bars", [
    ("under 0.30% of price", series(2, (100, 1, 0.25))),
    ("the next bar goes most of the way too", series(2, (100, 1, 1.0), at={101: (100.8, 100)})),
    ("so does the bar before", series(2, (100, 1, 1.0), at={99: (100.8, 100)})),
    ("a wick on both sides is under 70% of the candle", series(2, (100, 1, 1.0), (100, -1, 0.8))),
])
def test_what_is_not_a_pbar(why, bars):
    assert find(bars) == [], why


def test_closed_on_the_trading_day_normal_price_reached_the_target():
    # Two neighbouring bars trade there, so neither is a stray print. Day 6 of
    # the data is the Monday after a weekend: five trading days on, not seven.
    hit = 5 * DAY + 40
    (p,) = find(series(8, (100, 1, 1.0), at={hit: (101.1, 100), hit + 1: (101.1, 100)}))
    assert (p["status"], p["days"], p["chance"]) == ("closed", 5, None)
    assert p["end_time"] == str(series(8).time[hit])
    (same,) = find(series(2, (100, 1, 1.0), at={150: (101.1, 100), 151: (101.1, 100)}))
    assert (same["status"], same["days"]) == ("closed", 0)


def test_another_stray_print_does_not_close_it():
    first = find(series(3, (100, 1, 1.0), (400, 1, 1.5)))
    assert [p["status"] for p in first] == ["open", "open"]


def test_the_last_bar_closes_it_only_with_its_body():
    bars = series(2, (100, 1, 1.0))
    bars.high[-1] = 102.0                                   # may be a stray print: not known yet
    assert find(bars)[0]["status"] == "open"
    bars.close[-1] = 101.5
    assert find(bars)[0]["status"] == "closed"


def test_expires_after_ten_trading_days():
    assert find(series(11, (100, 1, 1.0)))[0]["status"] == "open"
    (p,) = find(series(12, (100, 1, 1.0)))
    assert (p["status"], p["days"]) == ("expired", 10)
    assert p["end_time"] == str(series(12).time[11 * DAY - 1])
    # A touch on day 11 is too late.
    late = find(series(13, (100, 1, 1.0), at={11 * DAY + 5: (101.1, 100), 11 * DAY + 6: (101.1, 100)}))
    assert late[0]["status"] == "expired"


def test_the_same_print_twice_is_one_pbar():
    assert len(find(series(2, (100, 1, 1.0), (110, 1, 1.0)))) == 1


def test_forming_until_the_confirming_bar_closes():
    bars = series(1, (DAY - 2, 1, 1.0))
    end = START + timedelta(minutes=5 * DAY)
    assert find(bars, now=end - timedelta(minutes=1))[0]["forming"] is True
    assert find(bars, now=end)[0]["forming"] is False


def test_chance_falls_with_distance_and_rises_with_time():
    far, near = pbars.touch_chance(110, 100, 0.01, 5), pbars.touch_chance(101, 100, 0.01, 5)
    assert far < near and pbars.touch_chance(101, 100, 0.01, 1) < near
    # |ln(1.01)| / (1.031 x 1% x sqrt 1), two-sided normal tail.
    assert pbars.touch_chance(101, 100, 0.01, 1) == pytest.approx(33.45, abs=0.05)


def test_opposite_level_mirrors_the_target_and_says_when_price_got_there():
    (p,) = find(series(3, (100, 1, 1.0)))
    assert np.log(p["tip"] / p["ref"]) == pytest.approx(-np.log(p["opp"] / p["ref"]))
    assert (p["opp_time"], p["opp_days"]) == (None, None)
    low = {DAY + 40: (100, 98.9), DAY + 41: (100, 98.9)}
    (q,) = find(series(3, (100, 1, 1.0), at=low))
    assert (q["status"], q["opp_days"], q["opp_time"]) == ("open", 1, str(series(3).time[DAY + 40]))
    # Reached only after the target: the p-bar was over by then.
    (r,) = find(series(3, (100, 1, 1.0), at={150: (101.1, 100), 151: (101.1, 100), **low}))
    assert (r["status"], r["opp_time"]) == ("closed", None)


def test_the_first_four_hours_say_how_far_price_went_toward_the_opposite_level():
    def first(**kw):
        (p,) = find(series(3, (100, 1, 1.0), **kw))
        return p, (p["ref"] - p["opp_move_4h_price"]) / (p["ref"] - p["opp"]) * 100

    # Quiet: the lows sit 0.02 under the close that confirmed it.
    p, pct = first()
    assert p["opp_move_4h_price"] == pytest.approx(100.0) and p["opp_move_4h_partial"] is False
    assert p["opp_move_4h"] == pytest.approx(pct, abs=0.05) and 1 < p["opp_move_4h"] < 3
    # Two bars at 99.5 inside the first 48 after the confirming bar count...
    q, pct = first(at={130: (100, 99.5), 131: (100, 99.5)})
    assert q["opp_move_4h_price"] == pytest.approx(99.5) and q["opp_move_4h"] == pytest.approx(pct, abs=0.05)
    assert 50 < q["opp_move_4h"] < 55
    # ...a lone stray wick there does not (normal trading, as for the touch)...$
    assert first(at={130: (100, 99.8)})[0]["opp_move_4h"] == p["opp_move_4h"]
    # ...nor does a dip after those four hours.
    assert first(at={160: (100, 99.5), 161: (100, 99.5)})[0]["opp_move_4h"] == p["opp_move_4h"]
    # Past the opposite level in them: over 100%, and the touch says so too.
    r, _ = first(at={130: (100, 98.9), 131: (100, 98.9)})
    assert r["opp_move_4h"] > 100 and r["opp_days"] == 0
    # A target below: highs never went above where it opened.
    (d,) = find(series(3, (100, -1, 1.0)))
    assert d["side"] == "down" and d["opp_move_4h"] == 0.0


def test_the_first_four_hours_are_partial_until_they_are_over():
    (p,) = find(series(1, (DAY - 20, 1, 1.0)))
    assert p["opp_move_4h_partial"] is True and p["opp_move_4h"] is not None


def walk(days: int, seed: int = 1, loud: range = range(174, 246), bounce: float = 0.0) -> PriceBars:
    """A random walk that moves four times as much in the ``loud`` slots of
    each session, and optionally bounces ``bounce`` between two quotes."""
    rng = np.random.default_rng(seed)
    s = series(days)
    n = len(s.close)
    size = np.where(np.isin(np.arange(n) % DAY, loud), 0.0016, 0.0004)
    c = 100 * np.exp(np.cumsum(rng.normal(0, size))) * (1 + bounce * (np.arange(n) % 2))
    o = np.r_[c[0], c[:-1]]
    return PriceBars(None, 5, s.time, o, np.maximum(o, c), np.minimum(o, c), c, np.ones(n))


def travel(bars, upto=None):
    days = pbars._trading_days(bars.time, 4)
    order = {d: k for k, d in enumerate(sorted(set(days)))}
    t = pbars._Travel(bars.time[:upto], bars.close[:upto], np.array([order[d] for d in days])[:upto], pbars.PBarParams())
    return t


def test_four_hour_travel_knows_the_time_of_day():
    t = travel(walk(30))
    quiet, before_open = t.sigma(28 * DAY + 60), t.sigma(28 * DAY + 173)
    # 48 loud slots against 48 quiet ones: four times the size of move.
    assert before_open / quiet == pytest.approx(4, rel=0.35)
    # The walk's true 4-hour move is 0.0016 x sqrt(48).
    assert before_open == pytest.approx(0.0016 * np.sqrt(48), rel=0.3)


def test_four_hour_travel_uses_no_later_bar_and_needs_history():
    bars, j = walk(30), 20 * DAY + 90
    assert travel(bars).sigma(j) == travel(bars, j + 1).sigma(j)
    assert travel(bars).sigma(5 * DAY) is None


def test_four_hour_chance_falls_with_distance_and_matches_what_happens():
    bars = walk(60, seed=4)
    t, said, got = travel(bars), [], []
    for j in range(12 * DAY, 59 * DAY, 37):
        s = t.sigma(j)
        level = bars.close[j] * np.exp(0.8 * s)
        said.append(t.chance(level, bars.close[j], s))
        got.append(bars.close[j + 1:j + 49].max() >= level)
    assert np.mean(said) == pytest.approx(100 * np.mean(got), abs=8)
    near, far = (t.chance(100 * np.exp(k * s), 100, s) for k in (0.3, 2.0))
    assert near > 60 > 10 > far
    assert t.chance(100 * np.exp(-0.3 * s), 100, s) == near, "both sides alike"


def test_no_chance_when_prices_only_bounce():
    bars = walk(30, bounce=0.02)
    i = 29 * DAY + 100
    bars.high[i] = max(bars.open[i], bars.close[i]) * 1.2
    block = pbars.find(bars, shift_hours=4, now=LATER)
    assert block["jumpy"] is True and block["items"]
    assert {block["items"][-1][k] for k in ("chance", "chance_4h", "opp_chance_4h", "chance_4h_start")} == {None}


def test_open_pbar_carries_both_chances_and_the_starting_one():
    bars = walk(30)
    i = 29 * DAY + 100
    bars.high[i] = max(bars.open[i], bars.close[i]) * 1.006
    # As it stood five bars later, before price could get to either level.
    cut = PriceBars(None, 5, *(getattr(bars, k)[:i + 6] for k in ("time", "open", "high", "low", "close", "volume")))
    p = pbars.find(cut, shift_hours=4, now=LATER)["items"][-1]
    assert p["status"] == "open" and p["opp_time"] is None
    assert all(0 < p[k] < 100 for k in ("chance_4h", "opp_chance_4h", "chance_4h_start"))
    # Whichever level is nearer now is the likelier one.
    price = cut.close[-1]
    nearer_tip = abs(np.log(p["tip"] / price)) < abs(np.log(p["opp"] / price))
    assert (p["chance_4h"] >= p["opp_chance_4h"]) == nearer_tip


def place(items, bars, step, **kw):
    """Placed on every ``step``-th bar, as bars of that size."""
    t = bars.time[::step]
    return pbars.place(items, times=t, high=bars.high[::step], low=bars.low[::step],
                       kind="minute", minutes=5 * step, shift_hours=4, **kw)


def test_placed_on_the_bar_that_holds_it_at_any_bar_size():
    hit = DAY + 40
    bars = series(3, (100, 1, 1.0), at={hit: (101.1, 100), hit + 1: (101.1, 100)})
    items = find(bars)
    assert [(p["i"], p["end_i"]) for p in place(items, bars, 1)] == [(100, hit)]
    assert [(p["i"], p["end_i"]) for p in place(items, bars, 12)] == [(100 // 12, hit // 12)]
    daily = np.array(["2026-01-05", "2026-01-06", "2026-01-07"], dtype="datetime64[s]")
    (p,) = pbars.place(items, times=daily, high=None, low=None, kind="daily", minutes=None, shift_hours=4)
    assert (p["i"], p["end_i"]) == (0, 1)


def test_before_the_window_gap_and_still_open():
    bars = series(3, (100, 1, 1.0), (DAY + 10, -1, 1.0))
    items = find(bars)
    late = dict(high=None, low=None, kind="minute", minutes=5, shift_hours=4)
    # The window starts on day 2: the first p-bar is from before it, both run to the last bar.
    got = pbars.place(items, times=bars.time[DAY:], **late)
    assert [(p["i"], p["end_i"]) for p in got] == [(-1, 2 * DAY - 1), (10, 2 * DAY - 1)]
    # Regular hours only: a pre-market p-bar goes to the next bar there is.
    rth = np.r_[bars.time[50:60], bars.time[200:210]]
    assert pbars.place(items[:1], times=rth, **late)[0]["i"] == 10
    # Over before the window: left out.
    done = find(series(3, (100, 1, 1.0), at={150: (101.1, 100), 151: (101.1, 100)}))
    assert pbars.place(done, times=bars.time[DAY:], **late) == []


def test_on_one_minute_bars_it_sits_on_the_minute_that_made_the_tip():
    bars = series(2, (100, 1, 1.0))
    (item,) = find(bars)
    t0 = bars.time[100]
    minutes = t0 + np.arange(-5, 10).astype("timedelta64[m]")
    high = np.full(15, 100.02)
    high[5 + 3] = 101.02
    (p,) = pbars.place([item], times=minutes, high=high, low=high, kind="minute", minutes=1, shift_hours=4)
    assert p["i"] == 8


# ----------------------------------------------------------------------
# Endpoint
# ----------------------------------------------------------------------


class PBarProvider(MockProvider):
    """The mock, with one open and one closed p-bar on its 5-minute bars."""

    def get_price_history(self, instrument, **kw):
        plan = kw.get("plan")
        if plan is None or plan.frequency != 5 or plan.frequency_type != "minute":
            return super().get_price_history(instrument, **kw)
        hit = 6 * DAY
        s = series(8, (5 * DAY, 1, 1.0), (7 * DAY, -1, 1.0), at={hit: (101.1, 100), hit + 1: (101.1, 100)})
        return PriceBars(instrument, 5, s.time, s.open, s.high, s.low, s.close, s.volume, {})


@pytest.fixture
def client(tmp_path):
    set_provider(CachedProvider(PBarProvider(), ChainStore(tmp_path / "t.db")))
    with TestClient(app) as c:
        yield c


def test_endpoint_adds_the_block_only_when_asked(client):
    url = "/api/technicals?symbol=QQQ&range=5D&interval=5m&session=eth"
    assert "pbars" not in client.get(url).json()
    d = client.get(url + "&pbars=true").json()
    b = d["pbars"]
    assert b["available"] and [p["status"] for p in b["items"]] == ["closed", "open"]
    for p in b["items"]:
        assert d["time"][p["i"]] == p["time"]
    assert b["price"] == d["close"][-1]
    assert {"pbar", "pbar_chance", "pbar_4h"} <= {r["key"] for r in d["rules"]}


@pytest.mark.parametrize("symbol, query", [
    ("ES", "range=5D&interval=5m"), ("ES", "range=5D&interval=5m&adjust=false"), ("ES", "range=1Y&interval=1D"),
    ("QQQ", "range=5Y&interval=1W"), ("QQQ", "range=3M&interval=4h&session=rth"), ("USO", "range=1D&interval=1m&session=eth"),
])
def test_endpoint_indexes_stay_on_the_chart_at_every_bar_size(client, symbol, query):
    d = client.get(f"/api/technicals?symbol={symbol}&{query}&pbars=true").json()
    assert d["available"] and d["pbars"]["available"], d.get("reason") or d["pbars"]
    for p in d["pbars"]["items"]:
        assert -1 <= p["i"] <= p["end_i"] < len(d["close"])


def test_endpoint_survives_a_failed_five_minute_fetch(client, monkeypatch):
    from gexdash import server
    real = server._tech_bars

    async def fails(inst, source, plan):
        if plan.frequency == 5:
            raise server._NoBars("no 5-minute data")
        return await real(inst, source, plan)

    monkeypatch.setattr(server, "_tech_bars", fails)
    d = client.get("/api/technicals?symbol=QQQ&range=1Y&interval=1D&pbars=true").json()
    assert d["available"] and d["pbars"]["available"] is False and "no 5-minute data" in d["pbars"]["reason"]


# ----------------------------------------------------------------------
# static/pbars.js under node
# ----------------------------------------------------------------------


def run_js(checks: str) -> None:
    if not NODE:
        pytest.skip("node is not installed")
    script = "".join((STATIC / f).read_text() for f in ("tz.js", "technicals.js", "pbars.js")) + """
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
const ok = (cond, what) => { if (!cond) throw new Error(what); };
const eq = (got, want, what) => {
  if (JSON.stringify(got) !== JSON.stringify(want))
    throw new Error(`${what}: got ${JSON.stringify(got)}, want ${JSON.stringify(want)}`);
};
const P = (o) => ({ side: "up", tip: 110, ref: 100, move: 10, status: "open", days: 2, i: 10, end_i: 99,
                    time: "2026-12-15T13:25:00", end_time: null, chance: 40, forming: false,
                    opp: 90.91, opp_time: null, opp_days: null, chance_4h: 31.4, opp_chance_4h: 28.6, chance_4h_start: 30, ...o });
const O = { lo: 0, hi: 100, x: (i) => 8 + (i + 0.5) * 8, left: 8, right: 808, padR: 78, top: 20, bottom: 140 };
""" + checks + '\nconsole.log("ok");\n'
    r = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr or r.stdout


def test_js_up_is_blue_above_zero_and_down_is_red_below_by_the_move():
    run_js("""
const items = [P({ tip: 110 }), P({ side: "down", tip: 95, i: 30 })];
const out = pbarPaneMarkup({ price: 100, items }, O).parts.join("");
const lines = [...out.matchAll(/class="pbar open" style="--c:(.*?)">.*?class="pbar-line" x1="(.*?)" x2=".*?" y1="(.*?)" y2="(.*?)"/g)];
eq(lines.map((m) => m[1]), ["var(--pos)", "var(--neg)"], "blue up, red down");
const len = lines.map((m) => Number(m[3]) - Number(m[4]));
ok(len[0] > 0 && len[1] < 0, "up goes up, down goes down");
ok(Math.abs(len[0] / len[1] + 2) < 0.02, `a move twice as big is twice as tall: ${len}`);
eq(lines.map((m) => Number(m[3])), [80, 80], "both start at the centre line");
""")


def test_js_open_is_measured_from_the_current_price_and_closed_keeps_its_move():
    run_js("""
eq(pbarMove(P({ tip: 110, move: 10 }), 104), 6, "open");
eq(pbarMove(P({ tip: 110, move: 10, status: "closed" }), 104), 10, "closed");
eq([P({ days: 0 }), P({ days: 1 }), P({ days: 4 }), P({ forming: true }), P({ status: "closed", days: 0 }),
    P({ status: "closed", days: 3 }), P({ status: "expired", days: 10 })].map(pbarState),
   ["open <1 day", "open 1 day", "open 4 days", "confirming", "closed same day", "closed day 3", "expired after 10 days"], "wording");
""")


def test_js_closed_mark_sits_on_the_day_it_closed_and_old_ones_start_at_the_left_edge():
    run_js("""
const closed = P({ status: "closed", days: 3, i: -1, end_i: 60, end_time: "2026-12-18T15:00:00" });
const out = pbarPaneMarkup({ price: 100, items: [closed] }, O);
const html = out.parts.join("");
ok(html.includes(`<circle cx="${O.x(60).toFixed(1)}"`), "mark at its closing bar");
ok(html.includes(">closed day 3</text>"), "labelled");
eq(out.geom.marks[0].x, 11, "from before the window: left edge");
// Closed past the right of the view: no mark yet, and nothing for one that ended before it.
ok(!pbarPaneMarkup({ price: 100, items: [closed] }, { ...O, hi: 50 }).parts.join("").includes("<circle"), "not in view");
eq(pbarVisible([closed], 61, 100).length, 0, "over before the view");
""")


def test_js_labels_never_overlap_and_lines_in_one_slot_stay_apart():
    run_js(r"""
const items = Array.from({ length: 12 }, (_, k) => P({ i: 40 + (k % 3), tip: 103 + k * 0.4 }));
const xs = pbarXs(items.slice().sort((a, b) => a.i - b.i), 0, (i) => i, 0);
for (let k = 1; k < xs.length; k++) ok(xs[k] - xs[k - 1] >= 4, "4px apart");
const taken = [], box = { left: 0, right: 100, top: 0, bottom: 40 };
ok(pbarFit("label", [{ x: 10, y: 20, anchor: "start" }], taken, box), "free");
eq(pbarFit("label", [{ x: 12, y: 22, anchor: "start" }], taken, box), null, "taken");
eq(pbarFit("label", [{ x: 98, y: 20, anchor: "start" }], taken, box), null, "outside");
const own = {}, rect = { l: 0, r: 100, t: 0, b: 40, own };
ok(pbarFit("label", [{ x: 10, y: 20, anchor: "start" }], [rect], box, own), "its own mark does not block it");
eq(pbarFit("label", [{ x: 10, y: 20, anchor: "start" }], [rect], box, {}), null, "another's does");
// Four closing on one bar: the label shortens before it is dropped, and none overlaps.
const crowd = [1, 2, 3, 4].map((k) => P({ status: "closed", days: k, i: 20 + k, end_i: 60, move: 6 + k * 0.2 }));
const texts = [...pbarPaneMarkup({ price: 100, items: crowd }, O).parts.join("").matchAll(/<text class="pbar-label closed"[^>]*>([^<]*)</g)].map((m) => m[1]);
const dots = [...pbarPaneMarkup({ price: 100, items: crowd }, O).parts.join("").matchAll(/<circle cx="(.*?)" cy="(.*?)"/g)].map((m) => [Number(m[1]), Number(m[2])]);
dots.forEach((a, i) => dots.slice(i + 1).forEach((b) => ok(Math.abs(a[0] - b[0]) >= 7.9 || Math.abs(a[1] - b[1]) >= 7.9, "dots apart")));
ok(texts.length >= 1 && texts.every((t) => /^(closed day \d|\dd)$/.test(t)), texts.join("|"));
""")


def test_js_title_names_open_targets_days_and_an_old_server_is_explained():
    run_js("""
tech.geom = { innerW: 1100 };
const d = { available: true, close: [100], pbars: { available: true, price: 100, items: [P({ tip: 94, side: "down" }), P({ tip: 102 })] } };
const t = pbarTitle(d, 0, true).replace(/<[^>]+>/g, "");
ok(t.startsWith("P-Bars▲102.00 +2.00 (+2.0%) · open 2 days · 4h 31%, opposite 29% · by day 10 40%"), t);
ok(t.includes("▼94.00 −6.00 (−6.0%)"), t);
ok(pbarTitle({ ...d, pbars: { ...d.pbars, items: [] } }, 0, true).includes("none open"), "none");
eq(pbarNotes(d), [], "drawn: no note");
ok(pbarNotes({ available: true })[0].includes("restart gexdash"), "old server");
const went = pbarTitle({ ...d, pbars: { ...d.pbars, items: [P({ tip: 102, opp_time: "2026-12-17T17:00:00", opp_days: 0, opp_chance_4h: null, chance_4h: 1.2 })] } }, 0, true).replace(/<[^>]+>/g, "");
ok(went.includes("open 2 days · went opposite first · 4h &lt;2% · by day 10 40%"), went);
const older = P({}); delete older.chance_4h;
ok(pbarNotes({ ...d, pbars: { ...d.pbars, items: [older] } })[0].includes("restart gexdash"), "server without the 4-hour chance");
ok(pbarNotes({ ...d, pbars: { ...d.pbars, jumpy: true } })[0].includes("jump about"), "jumpy prices explained");
tech.layers.pbars = false;
eq([pbarBlock(d), pbarNotes({ available: true })], [null, []], "switched off");
""")


def test_index_loads_pbars_js_after_technicals_and_before_app():
    html = (STATIC / "index.html").read_text()
    assert html.index("/static/technicals.js") < html.index("/static/pbars.js") < html.index("/static/app.js")
