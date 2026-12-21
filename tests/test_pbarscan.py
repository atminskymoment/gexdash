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
    assert r["went_opposite"] is False and 1 <= r["chance"] <= 99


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
    when, payload = server._scan_cache["all"]
    server._scan_cache["all"] = (when - server._SCAN_MIN_SECONDS - 1, payload)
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
