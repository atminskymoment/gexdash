"""The P-Bars view: the stocks scanned, the rows each one gives, the scan
endpoint's caching and failures, and static/pbarscan.js (under node)."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from gexdash import instruments, pbars, pbarscan
from gexdash.bars import PriceBars
from gexdash.providers.base import PriceHistoryUnavailable
from gexdash.providers.mock import MockProvider
from gexdash.server import app, set_provider
from gexdash.store import CachedProvider, ChainStore
from test_pbars import DAY, LATER, series

STATIC = Path(__file__).resolve().parents[1] / "gexdash" / "static"
NODE = shutil.which("node")


# ----------------------------------------------------------------------
# The lists
# ----------------------------------------------------------------------


def test_qqq_spy_twenty_five_nasdaq_and_thirty_dow_stocks_each_scanned_once():
    etf = [s for s, _ in pbarscan.GROUPS["etf"]["members"]]
    ndx = [s for s, _ in pbarscan.GROUPS["ndx"]["members"]]
    dow = [s for s, _ in pbarscan.GROUPS["dow"]["members"]]
    assert etf == ["QQQ", "SPY"]
    assert (len(ndx), len(set(ndx)), len(dow), len(set(dow))) == (25, 25, 30, 30)
    every = pbarscan.symbols()
    assert len(every) == len(set(every)) == len(set(etf) | set(ndx) | set(dow)) == 49
    assert every[:2] == etf and every[2:27] == ndx   # the ETFs, then the Nasdaq list, largest first


def test_a_stock_in_both_lists_belongs_to_both():
    assert pbarscan.groups_of("AAPL") == ["ndx", "dow"]
    assert pbarscan.groups_of("GS") == ["dow"] and pbarscan.groups_of("MU") == ["ndx"]
    assert pbarscan.groups_of("QQQ") == ["etf"] and pbarscan.groups_of("SPY") == ["etf"]


def test_every_ticker_resolves_and_has_a_name():
    names = pbarscan.names()
    for s in pbarscan.symbols():
        assert names[s] and instruments.resolve(s).quote_symbol == s


# ----------------------------------------------------------------------
# Rows
# ----------------------------------------------------------------------


def block(bars):
    return pbars.find(bars, shift_hours=4, now=LATER)


def test_rows_are_the_open_pbars_with_the_move_left_from_the_last_price():
    b = block(series(4, (3 * DAY, -1, 1.0)))
    (open_,) = b["items"]
    b["items"] = [{**open_, "status": "closed"}, {**open_, "status": "expired"}, open_]
    (r,) = pbarscan.rows("AAPL", b)
    assert (r["symbol"], r["side"], r["price"]) == ("AAPL", "down", b["price"])
    assert r["left"] == pytest.approx(r["tip"] - b["price"]) and r["left"] < 0
    assert r["left_pct"] == pytest.approx(100 * r["left"] / b["price"])
    assert r["went_opposite"] is False and r["opp_time"] is None and r["opp_days"] is None
    assert r["opp"] == pytest.approx(r["ref"] ** 2 / r["tip"]) and 1 <= r["chance"] <= 99


def test_no_rows_without_a_price():
    assert pbarscan.rows("AAPL", {"items": [], "price": None}) == []


# ----------------------------------------------------------------------
# GET /api/pbars/scan
# ----------------------------------------------------------------------


class ScanProvider(MockProvider):
    """One open p-bar on every stock's 5-minute bars but SPCX's, which fail.
    Counts the 5-minute fetches."""

    fetches = 0

    def get_price_history(self, instrument, **kw):
        plan = kw.get("plan")
        if plan is None or plan.frequency != 5 or plan.frequency_type != "minute":
            return super().get_price_history(instrument, **kw)
        ScanProvider.fetches += 1
        if instrument.quote_symbol == "SPCX":
            raise PriceHistoryUnavailable("no candles returned for SPCX")
        # A wick a little bigger for each stock, so the chances differ.
        size = 0.6 + 0.02 * pbarscan.symbols().index(instrument.quote_symbol)
        s = series(4, (3 * DAY, -1, size))
        return PriceBars(instrument, 5, s.time, s.open, s.high, s.low, s.close, s.volume, {})


@pytest.fixture
def client(tmp_path):
    ScanProvider.fetches = 0
    set_provider(CachedProvider(ScanProvider(), ChainStore(tmp_path / "t.db")))
    with TestClient(app) as c:
        yield c


def test_scan_lists_every_stock_and_its_open_pbars_highest_chance_first(client):
    d = client.get("/api/pbars/scan").json()
    assert d["available"] and d["lists_as_of"] == pbarscan.LISTS_AS_OF
    assert [s["symbol"] for s in d["symbols"]] == pbarscan.symbols()
    assert len(d["groups"]["ndx"]["symbols"]) == 25 and len(d["groups"]["dow"]["symbols"]) == 30
    assert d["groups"]["etf"]["symbols"] == ["QQQ", "SPY"]
    chances = [r["chance"] for r in d["items"]]
    assert len(chances) == len(pbarscan.symbols()) - 1 and chances == sorted(chances, reverse=True)
    assert {r["symbol"] for r in d["items"]} == set(pbarscan.symbols()) - {"SPCX"}
    assert {"pbar", "pbar_chance", "pbar_4h", "pbar_scan"} <= {r["key"] for r in d["rules"]}
    by = {s["symbol"]: s for s in d["symbols"]}
    assert by["AAPL"]["groups"] == ["ndx", "dow"] and by["AAPL"]["open"] == 1 and by["AAPL"]["ok"]
    assert "items" not in by["AAPL"]


def test_a_stock_that_fails_is_named_with_its_reason_and_the_rest_still_scan(client):
    d = client.get("/api/pbars/scan").json()
    (bad,) = [s for s in d["symbols"] if not s["ok"]]
    assert bad["symbol"] == "SPCX" and "no candles" in bad["reason"]
    assert any("did not load" in n for n in d["notes"])


def test_one_scan_serves_visits_and_a_rescan_needs_twenty_seconds(client, monkeypatch):
    from gexdash import server
    client.get("/api/pbars/scan")
    once = ScanProvider.fetches
    assert once == len(pbarscan.symbols())
    assert client.get("/api/pbars/scan").json()["age_seconds"] >= 0
    assert client.get("/api/pbars/scan?refresh=true").json()["available"]
    assert ScanProvider.fetches == once
    # Older than the rescan floor: refresh fetches again (the bar cache aside).
    when, payload, ttl = server._scan_cache["all"]
    server._scan_cache["all"] = (when - server._SCAN_MIN_SECONDS - 1, payload, ttl)
    server._tech_cache.clear()
    client.get("/api/pbars/scan?refresh=true")
    assert ScanProvider.fetches == 2 * once


def test_nothing_to_scan_when_no_stock_loads(client, monkeypatch):
    from gexdash import server

    async def fails(inst, source, plan):
        raise server._NoBars("not logged in")

    monkeypatch.setattr(server, "_tech_bars", fails)
    d = client.get("/api/pbars/scan").json()
    assert d["available"] is False and d["reason"] == "not logged in" and d["items"] == []


def test_a_stock_whose_fetch_raises_anything_is_a_row_not_a_failed_scan(client, monkeypatch):
    from gexdash import server
    real = server._tech_bars

    async def flaky(inst, source, plan):
        if inst.quote_symbol == "MSFT":
            raise KeyError("candles")
        return await real(inst, source, plan)

    monkeypatch.setattr(server, "_tech_bars", flaky)
    r = client.get("/api/pbars/scan")
    assert r.status_code == 200
    by = {s["symbol"]: s for s in r.json()["symbols"]}
    assert not by["MSFT"]["ok"] and by["MSFT"]["reason"] == "KeyError: 'candles'"
    assert by["AAPL"]["ok"]


def test_a_scan_in_which_nothing_loaded_is_not_kept(client, monkeypatch):
    from gexdash import server
    calls = []

    async def fails(inst, source, plan):
        calls.append(inst.quote_symbol)
        raise server._NoBars("feed down")

    monkeypatch.setattr(server, "_tech_bars", fails)
    client.get("/api/pbars/scan")
    assert "all" not in server._scan_cache
    client.get("/api/pbars/scan")
    assert len(calls) == 2 * len(pbarscan.symbols()), "the next visit scans again"


def test_a_scan_with_failures_is_kept_twenty_seconds_and_a_whole_one_two_minutes(client, monkeypatch):
    from gexdash import server
    client.get("/api/pbars/scan")                                   # SPCX fails
    assert server._scan_cache["all"][2] == server._SCAN_MIN_SECONDS
    server._scan_cache.clear()
    server._tech_cache.clear()
    monkeypatch.setattr(pbarscan, "symbols", lambda: [s for s in pbarscan.names() if s != "SPCX"])
    client.get("/api/pbars/scan")
    assert server._scan_cache["all"][2] == server._SCAN_TTL_SECONDS


def test_logging_in_or_out_drops_the_kept_scan(client, monkeypatch):
    from gexdash import server
    client.get("/api/pbars/scan")
    assert client.post("/api/auth/logout").json()["ok"]
    assert "all" not in server._scan_cache

    class Auth:                     # a login Schwab accepts
        configured = True
        callback_url = "https://127.0.0.1:8182"
        redirect_candidates = lambda self: [self.callback_url]
        exchange_code_value = lambda self, code, redirect_uri=None: {}
        status = lambda self: {"access_expires_in_minutes": 29, "refresh_expires_in_days": 7}

    client.get("/api/pbars/scan")
    monkeypatch.setattr(server, "_schwab_auth", lambda: Auth())
    assert client.post("/api/auth/exchange", json={"redirect_url": "https://127.0.0.1:8182/?code=abc"}).json()["ok"]
    assert "all" not in server._scan_cache


def test_a_login_failure_stops_the_scan_at_the_first_stock(client, monkeypatch):
    from gexdash import server
    calls = []

    async def logged_out(inst, source, plan):
        calls.append(inst.quote_symbol)
        raise server._NoBars("refresh failed -- the 7-day refresh token has likely expired.", auth=True)

    monkeypatch.setattr(server, "_tech_bars", logged_out)
    d = client.get("/api/pbars/scan").json()
    assert calls == [pbarscan.symbols()[0]]
    assert len(d["symbols"]) == len(pbarscan.symbols())
    assert all(not s["ok"] and "7-day" in s["reason"] and "auth" not in s for s in d["symbols"])
    assert d["available"] is False and "7-day" in d["reason"]


def test_a_provider_that_is_logged_out_is_asked_once(tmp_path):
    from gexdash.providers.base import NotAuthenticated

    class LoggedOut(ScanProvider):
        def get_price_history(self, instrument, **kw):
            ScanProvider.fetches += 1
            raise NotAuthenticated("not logged in; run `python -m gexdash.providers.schwab login`")

    ScanProvider.fetches = 0
    set_provider(CachedProvider(LoggedOut(), ChainStore(tmp_path / "t.db")))
    with TestClient(app) as c:
        d = c.get("/api/pbars/scan").json()
    assert ScanProvider.fetches == 1
    assert all("not logged in" in s["reason"] for s in d["symbols"])


# ----------------------------------------------------------------------
# What a scan stores, and the stored p-bars standing in for a failed stock
# ----------------------------------------------------------------------


def test_every_pbar_a_scan_finds_is_stored(client):
    from gexdash.server import get_provider
    client.get("/api/pbars/scan")
    stored = get_provider().store.pbar_history(session="eth")
    assert {p["symbol"] for p in stored} == set(pbarscan.symbols()) - {"SPCX"}
    assert all(p["status"] == "open" and p["price"] and p["first_seen"] == p["last_seen"] for p in stored)
    h = client.get("/api/pbars/history?symbol=AAPL").json()
    assert h["symbol"] == "AAPL" and h["count"] == 1 and h["items"][0]["side"] == "down"
    assert client.get("/api/pbars/history?status=open").json()["count"] == len(stored)
    assert client.get("/api/pbars/history?status=gone").status_code == 400


def test_a_stock_that_fails_later_shows_its_stored_pbars_marked_stale(client, monkeypatch):
    from gexdash import server
    monkeypatch.setattr(server, "_STORED_PBAR_DAYS", 3650)     # the test bars are from January 2026
    first = client.get("/api/pbars/scan").json()
    aapl = next(r for r in first["items"] if r["symbol"] == "AAPL")

    async def fails(inst, source, plan):
        raise server._NoBars("feed down")

    server._scan_cache.clear()
    monkeypatch.setattr(server, "_tech_bars", fails)
    d = client.get("/api/pbars/scan").json()
    assert d["available"] and not any(s["ok"] for s in d["symbols"])
    assert len(d["items"]) == len(first["items"]) and all(r["stale"] for r in d["items"])
    old = next(r for r in d["items"] if r["symbol"] == "AAPL")
    assert (old["tip"], old["price"], old["chance"]) == (aapl["tip"], aapl["price"], aapl["chance"])
    assert old["left_pct"] == pytest.approx(aapl["left_pct"]) and old["as_of"]
    by = {s["symbol"]: s for s in d["symbols"]}
    assert by["AAPL"]["stale_as_of"] == old["as_of"] and by["SPCX"]["stale_as_of"] is None
    assert any("last scanned" in n for n in d["notes"])
    assert "all" not in server._scan_cache, "only stale rows: not kept"


def test_a_pbar_too_old_to_be_active_is_not_shown_stale(client, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from gexdash import server
    from gexdash.server import get_provider
    long_ago = (datetime.now(timezone.utc) - timedelta(days=server._STORED_PBAR_DAYS + 1)).replace(tzinfo=None)
    get_provider().store.save_pbars("AAPL", "eth", [{
        "side": "up", "time": long_ago.isoformat(timespec="seconds"), "tip": 1, "ref": 1, "move": 1,
        "status": "open", "days": 1, "end_time": None, "opp": None, "opp_time": None, "chance": 50,
        "chance_4h": None, "opp_chance_4h": None, "chance_4h_start": None}], price=1.0, since=None)

    async def fails(inst, source, plan):
        raise server._NoBars("feed down")

    monkeypatch.setattr(server, "_tech_bars", fails)
    d = client.get("/api/pbars/scan").json()
    assert d["items"] == [] and d["available"] is False


def test_the_sqlite_store_keeps_updates_and_withdraws_pbars(tmp_path):
    from datetime import datetime, timezone
    store = ChainStore(tmp_path / "p.db")
    row = {"side": "down", "time": "2026-12-17T13:10:00", "tip": 638.46, "ref": 650.92, "move": -12.46,
           "status": "open", "days": 2, "end_time": None, "opp": 663.6, "opp_time": None, "chance": 22.4,
           "chance_4h": 0.6, "opp_chance_4h": 0.5, "chance_4h_start": 3.1}
    t0 = datetime(2026, 12, 21, 1, 0, tzinfo=timezone.utc)
    store.save_pbars("QQQ", "eth", [row], price=674.0, since="2026-12-10T00:00:00", seen_at=t0)
    store.save_pbars("QQQ", "eth", [{**row, "chance": 30.0}], price=670.0, since="2026-12-10T00:00:00")
    (got,) = store.pbar_history("QQQ")
    assert (got["chance"], got["price"], got["first_seen"]) == (30.0, 670.0, t0.isoformat())
    assert got["last_seen"] > got["first_seen"]
    store.save_pbars("QQQ", "eth", [], price=670.0, since="2026-12-18T00:00:00")
    assert store.pbar_history("QQQ")[0]["status"] == "open", "found before the window: kept"
    store.save_pbars("QQQ", "eth", [], price=670.0, since="2026-12-10T00:00:00")
    assert store.pbar_history("QQQ")[0]["status"] == "withdrawn"
    assert store.pbar_history("QQQ", status="open") == []
    assert store.health()["ok"] and store.health()["backend"] == "sqlite"


def test_health_names_the_store(client):
    d = client.get("/api/health").json()
    assert d["ok"] and d["database"]["backend"] == "sqlite"


# ----------------------------------------------------------------------
# The page
# ----------------------------------------------------------------------


def test_index_has_the_view_and_loads_its_script_before_app():
    html = (STATIC / "index.html").read_text()
    nav = html[html.index('<aside class="sidenav"'):html.index("</aside>")]
    assert 'id="view-pbars-btn"' in nav and 'data-view="pbars"' in nav and ">P-Bars<" in nav
    assert 'id="view-pbars"' in html and 'id="ps-root"' in html
    at = {f: html.index(f"/static/{f}") for f in ("technicals.js", "pbars.js", "vix.js", "pbarscan.js", "app.js")}
    assert max(at["technicals.js"], at["pbars.js"], at["vix.js"]) < at["pbarscan.js"] < at["app.js"]
    assert '"pbars"' in re.search(r"const VIEWS = \[[^\]]*\]", (STATIC / "app.js").read_text()).group(0)


def run_js(checks: str) -> None:
    if not NODE:
        pytest.skip("node is not installed")
    script = "".join((STATIC / f).read_text() for f in ("tz.js", "technicals.js", "pbars.js", "pbarscan.js")) + """
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
const ok = (cond, what) => { if (!cond) throw new Error(what); };
const eq = (got, want, what) => {
  if (JSON.stringify(got) !== JSON.stringify(want))
    throw new Error(`${what}: got ${JSON.stringify(got)}, want ${JSON.stringify(want)}`);
};
const R = (o) => ({ symbol: "AAPL", side: "up", tip: 110, ref: 100, price: 105, left: 5, left_pct: 4.76, move: 10,
                    time: "2026-12-15T13:25:00", days: 2, forming: false, chance: 40, chance_4h: 20,
                    chance_4h_start: 22, opp: 90.91, opp_chance_4h: 18, went_opposite: false, ...o });
const D = { available: true, groups: { ndx: { symbols: ["AAPL", "MU"] }, dow: { symbols: ["AAPL", "GS"] } },
            symbols: [], items: [R({ symbol: "MU", chance: 70 }), R({ symbol: "GS", chance: 55, chance_4h: 61 }),
                                 R({ chance: null, chance_4h: null }), R({ symbol: "MU", chance: 70, left_pct: -1 })] };
""" + checks + '\nconsole.log("ok");\n'
    r = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr or r.stdout


def test_js_rows_by_group_sorted_by_the_chance_chosen_with_no_chance_last():
    run_js("""
eq(psRows(D, "all").length, 4, "all");
eq(psRows(D, "dow").map((r) => r.symbol), ["GS", "AAPL"], "dow members only");
eq(psSort(psRows(D, "all"), "chance").map((r) => [r.symbol, r.left_pct]),
   [["MU", -1], ["MU", 4.76], ["GS", 4.76], ["AAPL", 4.76]], "by day 10, ties nearest first, none last");
eq(psSort(psRows(D, "all"), "chance_4h").map((r) => r.symbol)[0], "GS", "by the next 4 hours");
""")


def test_js_highlights_rows_at_or_above_the_threshold_only():
    run_js("""
ok(psLikely(R({ chance: 50 }), "chance", 50) && !psLikely(R({ chance: 49.9 }), "chance", 50), "at the threshold");
ok(!psLikely(R({ chance: null }), "chance", 50), "no chance, no highlight");
const html = psTableMarkup(psSort(psRows(D, "all"), "chance"), "chance", 60);
eq((html.match(/class="ps-likely"/g) || []).length, 2, "the two at 70%");
ok(html.includes("≥ 60%"), "the badge names the threshold");
ok(html.includes('data-sym="GS"') && html.includes("55%"), "the rest still listed");
ok(psTableMarkup([R({ went_opposite: true })], "chance", 50).includes("went opposite first"), "opposite reached");
""")


def test_js_every_header_but_the_flag_has_an_info_icon_with_its_description():
    run_js("""
for (const by of ["chance", "chance_4h"]) {
  const html = psTableMarkup([R({})], by, 50);
  const heads = [...html.matchAll(/<th[^>]*>(.*?)<.th>/g)].map((m) => m[1]);
  eq(heads.length, 14, "fourteen columns");
  ok(!heads[0].includes("ps-info"), "the flag column has none");
  heads.slice(1).forEach((h, n) => ok(/class="ps-info"[^>]*data-tip="[^"]{20,}"/.test(h), `column ${n + 1}: ${h}`));
  ok(heads[8].startsWith(PS_BY.find((b) => b.key === by).label), "the ranking chance comes first");
  ok(heads[8].includes(esc(PS_BY.find((b) => b.key === by).tip)), "with its own description");
  ok(heads[10].startsWith("Opposite<") && heads[11].startsWith("First 4h<") && heads[12].startsWith("Opposite 4h<"),
     "the opposite level's three columns");
  ok(heads[13].startsWith("Note"), "the tag column is named");
}
""")


def test_js_the_opposite_level_is_listed_and_its_columns_shaded_as_one_band():
    run_js("""
const html = psTableMarkup([R({})], "chance", 50);
eq((html.match(/<th class="num ps-opp">/g) || []).length, 3, "three shaded headers");
eq((html.match(/<td class="num ps-opp">/g) || []).length, 3, "three shaded cells a row");
ok(html.includes('<td class="num ps-opp">—</td>'), "no first-4h figure: a dash");
ok(html.includes(`<td class="num ps-opp">${techPx(90.91)}</td>`), "the opposite level's price");
ok(html.includes('<td class="num ps-opp">18%</td>'), "not hit: its 4-hour chance");
""")


def test_js_the_first_four_hours_column_gives_the_share_of_the_way_and_the_prices():
    run_js("""
const cell = (o) => psFirst4h(R({ opp_move_4h_price: 94.75, opp_move_4h_partial: false, ...o }));
const c = cell({ opp_move_4h: 57.4 });
ok(c.includes(">57%<"), c);
ok(c.includes(esc(`went as far as ${techPx(94.75)}: 57% of the way from where it opened, ${techPx(100)}, to the opposite level, ${techPx(90.91)}.`)), c);
ok(!c.includes("got there") && !c.includes("so far"), "under 100%, and the hours are over");
ok(cell({ opp_move_4h: 104.2 }).includes("It got there in those hours."), "past the level");
const zero = cell({ opp_move_4h: 0, side: "down" });
ok(zero.includes(">0%<") && zero.includes(esc(`never went above where it opened, ${techPx(100)}.`)), zero);
const running = cell({ opp_move_4h: 12, opp_move_4h_partial: true });
ok(running.includes('12% <span class="muted">so far</span>') && running.includes("not over yet"), running);
eq(cell({ opp_move_4h: null }), "—", "none");
""")


def test_js_a_hit_opposite_level_says_in_how_many_trading_days():
    run_js("""
const hit = (o) => psTableMarkup([R({ went_opposite: true, opp: 90.91, opp_time: "2026-12-16T15:05:00", ...o })], "chance", 50);
const when = techStamp("2026-12-16T15:05:00", "5m");
const h1 = hit({ opp_days: 1 });
ok(h1.includes(">hit in 1 day<") && !h1.includes(">reached<"), "one day");
ok(h1.includes(esc(`Price reached the opposite level, ${techPx(90.91)}, at ${when}, 1 trading day after the p-bar printed, before the target.`)), h1);
ok(hit({ opp_days: 3 }).includes(">hit in 3 days<"), "days");
const h0 = hit({ opp_days: 0 });
ok(h0.includes(">hit same day<") && h0.includes("the day the p-bar printed, before"), "same day");
// A stored row keeps no count, and may have no time either: no stray commas.
const bare = psTableMarkup([R({ went_opposite: true, opp: 90.91, opp_days: null })], "chance", 50);
ok(bare.includes(">hit<") && bare.includes(esc(`the opposite level, ${techPx(90.91)}, before the target.`)), bare);
""")


def test_js_a_stale_row_is_never_highlighted_and_says_when_it_was_stored():
    run_js("""
const old = R({ chance: 90, stale: true, as_of: "2026-12-21T01:05:00+00:00" });
ok(!psLikely(old, "chance", 50), "a stored chance is not a current one");
const html = psTableMarkup([old], "chance", 50);
ok(html.includes('class="ps-stale"') && !html.includes("ps-likely"), "dimmed, not highlighted");
const when = techStamp("2026-12-21T01:05:00Z", "5m");
ok(when.length > 5 && html.includes(esc(`stored, as of ${when}`)), `says when: ${when}`);
""")


def test_js_stocks_that_did_not_load_are_grouped_by_reason():
    run_js("""
const f = [{ symbol: "A", reason: "not logged in" }, { symbol: "B", reason: "no candles for B" },
           { symbol: "C", reason: "not logged in" }];
eq(psNotLoaded(f), [["not logged in", ["A", "C"]], ["no candles for B", ["B"]]], "most first");
eq(psNotLoaded([]), [], "none");
""")

