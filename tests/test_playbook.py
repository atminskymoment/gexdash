"""The Playbook card: each rule against a market built so the answer is known,
no look-ahead once the plan is fixed, the endpoint's choice of option chain,
and static/playbook.js (under node)."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from gexdash import instruments, playbook, server
from gexdash.bars import PriceBars
from gexdash.chain import build_chain
from gexdash.playbook import PlayParams, _checks, _greeks, _stance, _zone
from gexdash.providers.base import ProviderError
from gexdash.providers.mock import MockProvider
from gexdash.server import app, set_provider
from gexdash.sessions import EXCHANGE_TZ
from gexdash.store import CachedProvider, ChainStore

STATIC = Path(__file__).resolve().parents[1] / "gexdash" / "static"
NODE = shutil.which("node")
DAY = 288                                                    # 5-minute bars a session
MONDAY = datetime(2026, 1, 5, 1, 0, tzinfo=timezone.utc)      # Sunday 20:00 ET
PLAN = 160                                                   # bars of a session closed by 09:20 ET
OPEN = 162                                                   # the 09:30 bar


def bars(times, close, volume=None) -> PriceBars:
    c = np.asarray(close, dtype=float)
    o = np.r_[c[0], c[:-1]]
    stamps = np.array([t.replace(tzinfo=None) for t in times], dtype="datetime64[s]")
    return PriceBars(None, 5, stamps, o, np.maximum(o, c), np.minimum(o, c), c,
                     np.ones(len(c)) if volume is None else np.asarray(volume, dtype=float))


def market(days: int = 24, move=None, volume=None, stop: int = DAY, scale: float = 1.0) -> PriceBars:
    """A quiet walk at 100, then a last session that follows ``move``, a dict
    of {bar of the day: price} joined by straight lines, cut at ``stop``."""
    times = [MONDAY + timedelta(days=d + 2 * (d // 5), minutes=5 * k) for d in range(days) for k in range(DAY)]
    noise = np.random.default_rng(3).normal(0, 0.0006, len(times))
    close = 100 * np.exp(np.cumsum(noise) - np.linspace(0, noise.sum(), len(times)))
    vol = np.ones(len(times))
    first = (days - 1) * DAY
    if move:
        close[first:] = np.interp(np.arange(DAY), list(move), list(move.values()))
    if volume:
        vol[first:] *= volume
    end = first + stop
    return bars(times[:end], close[:end] * scale, vol[:end])


def daily(*highs, low: float = 90.0, end: date = date(2026, 2, 5)) -> PriceBars:
    """Daily bars whose highs are 101 except ``highs``: (days ago, price)."""
    n = 60
    h = np.full(n, 101.0)
    for ago, price in highs:
        h[n - 1 - ago] = price
    t = np.array([np.datetime64(end - timedelta(days=n - 1 - k), "s") for k in range(n)])
    return PriceBars(None, 1440, t, np.full(n, 100.0), h, np.full(n, low), np.full(n, 100.0), np.ones(n))


def chain(calls: dict, puts: dict, *, asof=None, spot: float = 100.0, key: str = "SPY"):
    """Open interest by strike, expiring 20 days after the market's last session."""
    asof = asof or datetime(2026, 2, 5, 13, 0, tzinfo=timezone.utc)
    rows = [{"strike": k, "expiry": datetime(2026, 2, 25, 20, 0), "right": r, "iv": 0.2,
             "open_interest": oi, "volume": 1} for r, side in (("C", calls), ("P", puts)) for k, oi in side.items()]
    return build_chain(instruments.get(key), spot, rows, asof=asof, oi_asof=asof.date())


BULL = {"calls": {99: 100, 101: 2000, 102: 9000, 106: 3000}, "puts": {95: 500, 98: 800}}


def build(five, *, days=None, book=None, **kw) -> dict:
    return playbook.build("SPY", five=five, daily=days or daily((20, 103.5), (40, 105.0), (55, 112.0)), shift_hours=4,
                          chain=book or chain(**BULL), source="SPY", **kw)


# ----------------------------------------------------------------- the plan


def test_the_fixture_puts_the_plan_bar_at_0920():
    t = market().time[23 * DAY + PLAN - 1].astype("datetime64[s]").astype(object).replace(tzinfo=timezone.utc)
    assert (t + timedelta(minutes=5)).astimezone(EXCHANGE_TZ).strftime("%a %H:%M") == "Thu 09:20"


def test_the_first_target_is_the_biggest_call_gamma_strike_within_reach():
    d = build(market(move={0: 99.5, PLAN: 100.4, 287: 100.4}))
    up = next(s for s in d["scenarios"] if s["side"] == 1)
    assert d["day"] == "2026-02-05" and d["fixed"] is True and d["price"] == pytest.approx(100.4, abs=0.02)
    assert up["target"]["strike"] == 102 and up["target"]["hit_time"] is None
    assert 0 < up["target"]["chance_4h_start"] < 100
    # 106 holds call gamma too, but lies beyond two normal daily moves.
    far = build(market(move={0: 99.5, PLAN: 100.4, 287: 100.4}), book=chain({106: 9000}, BULL["puts"]))
    assert next(s for s in far["scenarios"] if s["side"] == 1)["target"] is None


def test_a_fixed_plan_does_not_move_and_records_when_the_target_was_reached():
    path = {0: 99.5, PLAN: 100.4, 200: 102.2, 287: 102.4}
    early, late = (build(market(move=path, stop=s)) for s in (PLAN, DAY))
    assert early["fixed"] is False and late["fixed"] is True
    a, b = (next(s for s in d["scenarios"] if s["side"] == 1) for d in (early, late))
    assert a["target"]["price"] == b["target"]["price"] == 102.0
    assert {k: a["zone"][k] for k in ("near", "far", "start")} == {k: b["zone"][k] for k in ("near", "far", "start")}
    assert early["price"] == late["price"] and early["last"] != late["last"]
    assert early["checks"][1]["value"] < late["checks"][1]["value"], "the greeks are re-read at the newest price"
    assert a["state"] == "waiting" and b["state"] == "hit" and b["target"]["chance_4h"] is None
    five = market(move=path)
    first = next(k for k in range(23 * DAY + PLAN, len(five.close)) if five.high[k] >= 102)
    assert b["target"]["hit_time"] == str(five.time[first])


def test_strikes_are_converted_at_the_newest_shared_bar():
    path = {0: 99.5, PLAN: 100.4, 287: 100.4}
    own = market(move=path)
    d = playbook.build("ES", five=market(move=path, scale=10.07), daily=daily((20, 1060.0)), shift_hours=4,
                       chain=chain(**BULL), source="SPY", source_five=own)
    up = next(s for s in d["scenarios"] if s["side"] == 1)
    assert d["scale"] == pytest.approx(10.07) and up["target"]["price"] == pytest.approx(1027.14)
    # An ex-dividend morning: the ETF's own price steps down against the future.
    stepped = replace(own, close=np.where(np.arange(len(own.close)) >= 23 * DAY, own.close * 0.997, own.close))
    e = playbook.build("ES", five=market(move=path, scale=10.07), daily=daily((20, 1060.0)), shift_hours=4,
                       chain=chain(**BULL), source="SPY", source_five=stepped)
    assert e["scale"] == pytest.approx(10.07 / 0.997, rel=1e-4)


# ------------------------------------------------------------------ the zone


def zone(*highs, side: int = 1, **kw):
    d = build(market(move={0: 99.5, PLAN: 100.4, 287: 100.4}), days=daily(*highs, **kw))
    return next(s for s in d["scenarios"] if s["side"] == side)["zone"]


def swing(*points) -> PriceBars:
    """Daily bars with the given (high, low) each day."""
    h, l = (np.array(x, dtype=float) for x in zip(*points))
    t = np.array([np.datetime64(date(2026, 10, 1) + timedelta(days=k), "s") for k in range(len(h))])
    return PriceBars(None, 1440, t, l, h, l, h, np.ones(len(h)))


def test_the_zone_matches_the_one_drawn_on_the_analysts_chart():
    """ES fell from 7,897.50 to 6,898; the chart's 0.618 and 0.786 lines were
    drawn by hand from 6,894.50, at 7,498.25 and 7,671.25."""
    z = _zone(swing((7000, 6353.25), (7897.5, 7829), (7216.75, 6898), (7438, 7200)), 1, PlayParams())
    assert z["near"] == pytest.approx(7498.25, abs=2) and z["far"] == pytest.approx(7671.25, abs=2)
    assert (z["start"], z["turn"], z["start_day"], z["turn_day"]) == (7897.5, 6898, "2026-10-02", "2026-10-03")


def test_the_zone_on_the_way_down_is_the_mirror():
    z = _zone(swing((100, 80), (125, 110), (115, 105)), -1, PlayParams())
    assert (z["start"], z["turn"]) == (80, 125)
    assert z["near"] == pytest.approx(125 * (80 / 125) ** 0.618, abs=0.01) and z["far"] < z["near"]


def test_the_zone_needs_a_big_swing_with_room_left():
    assert zone((55, 112.0))["chance_10d"] > 0
    assert zone((55, 102.5), low=99.5) is None, "a small swing"
    assert zone((55, 101.5)) is None, "price is already past it"


def test_the_zone_ignores_the_day_it_is_made_on():
    assert zone((0, 130.0), (55, 112.0))["start"] == 112.0


def test_a_future_is_measured_on_its_own_prices_and_says_so():
    five = market(move={0: 99.5, PLAN: 100.4, 287: 100.4})
    d = build(five, days=daily((55, 113.5)), swings=daily((55, 112.0)))
    assert next(s for s in d["scenarios"] if s["side"] == 1)["zone"]["start"] == 112.0
    assert any("thinkorswim" in n for n in d["notes"])
    assert not any("thinkorswim" in n for n in build(five)["notes"])


# ---------------------------------------------------------------- the volume


def test_volume_is_judged_at_the_target_against_the_same_time_of_day():
    path = {0: 99.5, PLAN: 100.4, 200: 102.2, 287: 102.4}
    strong, usual = (next(s for s in build(market(move=path, volume=v))["scenarios"] if s["side"] == 1)["volume"]
                     for v in (1.5, None))
    assert strong == {"pace": 1.5, "share": 1.0, "strong": True, "at_hit": True}
    assert usual["pace"] == 1.0 and usual["strong"] is False
    before = build(market(move=path, stop=OPEN))
    assert next(s for s in before["scenarios"] if s["side"] == 1)["volume"] is None


# ---------------------------------------------------------------- the greeks

FALLING = {"value": 18.0, "previous": 20.0, "change_pct": -10.0}
#: The analyst's three screens, in the order they were posted.
WAITING = {"gex": 1.55e9, "delta": 3.10e9, "vanna": 76.1e6, "charm": -4.22e9, "flip": 7166.01}       # price 7163.44
AFTERNOON = {"gex": 15.21e9, "delta": 50.00e9, "vanna": 293.8e6, "charm": -71.91e9, "flip": 7145.0}  # 7193.27
MORNING = {"gex": 2.35e9, "delta": 17.29e9, "vanna": 113.3e6, "charm": -28.00e9, "flip": 7161.94}    # 7171.56


def checks(now, ref, spot, vix=FALLING):
    return _checks(now, ref, spot, vix, 1.0, PlayParams())


def test_the_three_screens_give_the_analysts_three_verdicts():
    """Bullish but waiting for the trigger; bullish with a trap; fully
    bullish because charm "massively decreased"."""
    waiting = checks(WAITING, None, 7163.44)
    assert _stance(waiting)["label"] == "Leaning bullish"
    assert "crossing it is the bullish trigger" in waiting[0]["text"]
    trap = _stance(checks(AFTERNOON, {**AFTERNOON, "charm": -60e9}, 7193.27))
    assert trap["label"] == "Bullish, trap risk" and trap["trap"] is True and trap["side"] == 1
    full = checks(MORNING, AFTERNOON, 7171.56)
    assert _stance(full)["label"] == "Fully bullish" and "61% smaller" in full[3]["text"]


@pytest.mark.parametrize("key, now, ref, vix, want", [
    ("gex", {"gex": -2e9}, {}, FALLING, 0),                          # negative, but above the flip
    ("gex", {"gex": -2e9, "flip": 7300.0}, {}, FALLING, -1),
    ("gex", {"flip": 7300.0}, {}, FALLING, 0),
    ("gex", {"flip": None}, {}, FALLING, 1),
    ("delta", {"delta": -1e9}, {}, FALLING, -1),
    ("vanna", {}, {}, {**FALLING, "change_pct": 8.0}, -1),
    ("vanna", {"vanna": -1e9}, {}, {**FALLING, "change_pct": 8.0}, 1),
    ("vanna", {}, {}, {**FALLING, "change_pct": -0.5}, 0),
    ("vanna", {}, {}, None, 0),
    ("charm", {"charm": -40e9}, {}, FALLING, -1),                    # 44% smaller: not half
    ("charm", {"charm": -90e9}, {}, FALLING, -1),
    ("charm", {"charm": 1e8}, {}, FALLING, 1),
    ("charm", {}, {"charm": 1e8}, FALLING, -1),
    ("charm", {}, None, FALLING, 0),
])
def test_each_check_reads_the_way_it_says(key, now, ref, vix, want):
    got = checks({**MORNING, **now}, None if ref is None else {**AFTERNOON, **ref}, 7171.56, vix)
    assert {c["key"]: c["state"] for c in got}[key] == want


def test_the_charm_check_says_the_arithmetic_disagrees():
    charm = checks(MORNING, AFTERNOON, 7171.56)[3]
    assert "analyst's rule" in charm["note"] and "dealers buying" in charm["note"] and "different expiry" in charm["note"]


@pytest.mark.parametrize("gex, delta, vanna, charm, label", [
    (1, 1, 1, 0, "Bullish"), (1, 1, 0, -1, "Leaning bullish"), (1, 1, -1, 1, "Mixed"), (0, 1, 0, 1, "Mixed"),
    (-1, -1, -1, -1, "Fully bearish"), (-1, -1, -1, 1, "Bearish"), (-1, -1, 0, 1, "Leaning bearish")])
def test_charm_qualifies_the_side_but_does_not_choose_it(gex, delta, vanna, charm, label):
    states = {"gex": gex, "delta": delta, "vanna": vanna, "charm": charm}
    assert _stance([{"key": k, "state": s} for k, s in states.items()])["label"] == label


def test_greeks_come_from_the_next_expiry_and_the_strikes_around_price():
    asof = datetime(2026, 2, 5, 14, 0, tzinfo=timezone.utc)

    def rows(day, strikes, oi):
        return [{"strike": k, "expiry": datetime(2026, 2, day, 21, 0), "right": "C", "iv": 0.2, "open_interest": oi, "volume": 1}
                for k in strikes]

    near = [100 + 0.1 * k for k in range(-60, 61)]
    both = build_chain(instruments.get("SPY"), 100.0, rows(5, near, 10) + rows(6, [100], 9999), asof=asof, oi_asof=asof.date())
    today = _greeks(both, 100.0, asof, PlayParams())
    cut = build_chain(instruments.get("SPY"), 100.0, rows(5, near[10:-10], 10), asof=asof, oi_asof=asof.date())
    assert today["expiry"] == "2026-02-05" and today["gex"] == pytest.approx(_greeks(cut, 100.0, asof, PlayParams())["gex"])
    assert _greeks(both, 100.0, asof + timedelta(hours=8), PlayParams())["expiry"] == "2026-02-06"
    assert _greeks(both, 100.0, asof + timedelta(days=3), PlayParams()) is None


def test_a_mixed_read_gives_levels_both_ways():
    d = build(market(move={0: 99.5, PLAN: 100.4, 287: 100.4}))
    assert [s["side"] for s in d["scenarios"]] == ([1, -1] if not d["stance"]["side"] else [d["stance"]["side"]])


@pytest.mark.parametrize("asof, kept", [
    (datetime(2026, 2, 4, 14, 0, tzinfo=timezone.utc), True),
    (datetime(2026, 2, 4, 22, 0, tzinfo=timezone.utc), False),       # after the close: that day's options are gone
    (datetime(2026, 2, 3, 14, 0, tzinfo=timezone.utc), False),       # a day too old
])
def test_charm_is_compared_only_with_a_chain_saved_the_previous_day(asof, kept):
    stored = chain({102: 100}, {98: 9000}, asof=asof)
    d = build(market(move={0: 99.5, PLAN: 100.4, 287: 100.4}), history=lambda day: stored)
    assert (d["reference"] is not None) is kept and (d["checks"][3]["was"] is not None) is kept
    assert any("nothing to be compared with" in n for n in d["notes"]) is not kept
    if kept:
        assert d["reference"]["day"] == "2026-02-04"


def test_the_chances_are_never_credited_to_the_greeks():
    notes = " ".join(build(market(move={0: 99.5, PLAN: 100.4, 287: 100.4}))["notes"])
    assert "greeks do not change them" in notes and "made no difference over the next 10 days" in notes


def test_too_little_history_is_a_reason_not_an_error():
    assert "five-minute bars" in build(market(days=1, stop=150))["reason"]


# -------------------------------------------------------------- the endpoint


class Feed(MockProvider):
    """Chains and bars as given; a missing chain is refused, as Schwab
    refuses futures options."""

    def __init__(self, chains, five):
        super().__init__()
        self.chains, self.five, self.asked = chains, five, []

    def get_chain(self, inst, max_dte=None):
        self.asked.append(inst.key)
        if inst.key not in self.chains:
            raise ProviderError("no such chain")
        return self.chains[inst.key]

    def get_price_history(self, inst, *, plan=None, **kw):
        return daily((20, 103.5), (40, 105.0), (55, 112.0)) if plan.interval_key == "1D" else self.five


@pytest.fixture
def serve(tmp_path):
    dbs = []

    def start(chains, **kw):
        feed = Feed(chains, market(move={0: 99.5, PLAN: 100.4, 287: 100.4}, **kw))
        dbs.append(tmp_path / f"{len(dbs)}.db")             # a stored chain would answer for a missing one
        set_provider(CachedProvider(feed, ChainStore(dbs[-1])))
        return feed
    with TestClient(app) as client:
        yield start, lambda s: client.get(f"/api/playbook?symbol={s}")


def test_es_falls_back_to_spy_when_spx_has_no_chain(serve):
    start, get = serve
    feed = start({"SPY": chain(**BULL, asof=datetime.now(timezone.utc))})
    d = get("ES").json()
    assert d["available"] and (d["symbol"], d["source"]) == ("ES", "SPY")
    assert feed.asked == ["SPX", "SPY"]


def test_a_chain_without_open_interest_is_not_read(serve):
    start, get = serve
    now = datetime.now(timezone.utc)
    start({"SPX": chain({102: 0}, {98: 0}, asof=now, key="SPX"), "SPY": chain(**BULL, asof=now)})
    assert get("SPX").json()["source"] == "SPY"


def test_no_chain_at_all_names_each_source(serve):
    start, get = serve
    start({})
    d = get("ES").json()
    assert d["available"] is False and "SPX: no such chain" in d["reason"] and "SPY: no such chain" in d["reason"]
    assert get("NOPE!").status_code == 404


def test_the_card_is_cached_and_a_swapped_provider_clears_it(serve):
    start, get = serve
    feed = start({"SPY": chain(**BULL, asof=datetime.now(timezone.utc))})
    assert get("SPY").json() == get("SPY").json() and feed.asked == ["SPY"]
    start({})
    assert get("SPY").json()["available"] is False


def test_the_card_compares_charm_with_the_chain_saved_the_previous_afternoon(serve):
    """The bars end on Thursday 5 February. Wednesday's chain was saved at
    15:20 ET and another fetched that evening, which must not hide it."""
    start, get = serve
    start({"SPY": chain(**BULL, asof=datetime.now(timezone.utc))})
    store = server.get_provider().store
    for hour in (20, 23):
        store.save(chain({102: 100}, {98: 9000}, asof=datetime(2026, 2, 4, hour, 20, tzinfo=timezone.utc)), "schwab")
    d = get("SPY").json()
    assert d["reference"]["day"] == "2026-02-04" and d["checks"][3]["was"] is not None
    assert "Without the previous afternoon" not in d["checks"][3]["text"] and d["saved"] is None


def test_the_mock_provider_serves_a_card_marked_synthetic(tmp_path):
    set_provider(CachedProvider(MockProvider(), ChainStore(tmp_path / "m.db")))
    with TestClient(app) as client:
        d = client.get("/api/playbook?symbol=ES").json()
    assert d["available"] and d["synthetic"] is True and len(d["checks"]) == 4


# --------------------------------------------------- static/playbook.js (node)


def run_js(checks: str) -> None:
    if not NODE:
        pytest.skip("node is not installed")
    script = "".join((STATIC / f).read_text() for f in ("tz.js", "technicals.js", "pbars.js", "playbook.js")) + """
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
const ok = (cond, what) => { if (!cond) throw new Error(what); };
const text = (html) => html.replace(/<[^>]+>/g, " ").replace(/\\s+/g, " ").trim();
const up = { side: 1, state: "hit",
  target: { price: 7347.37, strike: 725, why: "the most call gamma nearby", chance_4h: null, hit_time: "2026-12-18T16:00:00" },
  volume: { pace: 1.12, share: 0.647, strong: false, at_hit: true },
  zone: { near: 7499.65, far: 7672.09, start: 7897.5, start_day: "2026-10-06", turn: 6898, turn_day: "2026-11-20", reached_time: null, chance_10d: 58.5 } };
const down = { side: -1, state: "waiting", target: { price: 7195.36, strike: 710, why: "the most put gamma nearby", chance_4h: 19.8, hit_time: null }, volume: null, zone: null };
const D = { symbol: "ES", source: "SPY", price: 7255.25, last: 7373, time: "2026-12-18T14:20:00", fixed: true, params: { pace_strong: 1.2, share_strong: 0.55 },
  day: "2026-12-18", expiry: "2026-12-18", saved: "2026-12-18T20:20:41", trigger: { price: 7228.3, side: 1, above: true }, stance: { side: 1, bull: 3, bear: 0, of: 4, label: "Leaning bullish" }, scenarios: [up], read: ["One <b> line."], notes: ["n"], reference: { day: "2026-12-17" },
  checks: [{ key: "charm", label: "Charm", state: 1, value: -5e8, was: -1.5e9, show: "−$500.0M", text: "Smaller.", note: "The analyst's rule" }] };
""" + checks + '\nconsole.log("ok");\n'
    r = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr or r.stdout


def test_js_summary_gives_the_stance_the_target_and_the_zone():
    run_js("""
const t = text(playSummary(D));
ok(t.startsWith("Playbook ES Dec 18 ▲ Leaning bullish 3 of 4") && t.includes("first target 7,347 reached · then 7,500–7,672 (lower high)"), t);
const m = text(playSummary({ ...D, stance: { side: 0, bull: 2, bear: 1, of: 4, label: "Mixed" }, scenarios: [up, down] }));
ok(m.includes("Mixed 2 up, 1 down of 4") && m.includes("above 7,347 reached · below 7,195"), m);
""")


def test_js_body_shows_each_step_and_escapes_server_text():
    run_js("""
const html = playBody(D), t = text(html);
ok(html.includes("One &lt;b&gt; line."), "escaped");
ok(t.includes("SPY 725 strike") && t.includes("Reached") && t.includes("1.1× usual, 65% buying"), t);
ok(t.includes("Not strong when the target was reached") && t.includes("61.8–78.6% of the way back from 6,898 (Nov 20) to 7,898 (Oct 6); a turn there is a lower high"), t);
ok(/5[89]% chance of reaching 7,500 in 10 trading days/.test(t), t);
ok(t.includes("was −$1.5B on Dec 17, 15:20 ET") && t.includes("The analyst's rule"), t);
ok(t.includes("Gamma flip, the trigger: 7,228 (price is above it)") && t.includes("Levels fixed") && t.includes("from SPY options expiring Dec 18"), t);
ok(!text(playBody({ ...D, reference: null })).includes("was −"), "nothing to compare with");
ok(/Options saved .*for the next trading day's charm check/.test(t) && !text(playBody({ ...D, saved: null })).includes("Options saved"), t);
const b = text(playSteps(down, { ...D, scenarios: [up, down] }));
ok(b.includes("If it goes down") && b.includes("20% chance in the next 4 trading hours") && b.includes("no swing large enough"), b);
ok(!/undefined|NaN|null/.test(t + b), t + b);
ok(text(playBody({ ...D, fixed: false })).includes("until 09:20 ET"), "a plan that still moves says so");
""")


def test_index_loads_playbook_js_before_app_and_has_both_cards():
    html = (STATIC / "index.html").read_text()
    assert html.index("/static/pbars.js") < html.index("/static/playbook.js") < html.index("/static/app.js")
    assert 'id="play-terminal"' in html and 'id="play-chart"' in html
