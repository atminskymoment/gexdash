"""The VIX view: CBOE file parsing, the term structure, the index chart and
their endpoints (vix.py), plus the pure helpers in static/vix.js.

Every CBOE file here is synthetic, written in the shape CBOE publishes, so the
suite never touches the network. The shapes that matter, as observed on
2026-11-28:

* the settlement file lists every product, and weekly VX contracts beside
  the monthlies;
* a contract's history row on a day with no trades carries zeros, and
  sometimes placeholder highs and lows (16.80 / 39.75);
* most index history files are ``DATE,OPEN,HIGH,LOW,CLOSE``, but VIXMO and SPX
  are ``DATE,<NAME>``, a close only.
"""

from __future__ import annotations

import shutil
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from gexdash import vix
from gexdash.providers.base import QuoteProvider
from gexdash.providers.mock import MockProvider
from gexdash.server import app, set_cboe, set_provider
from gexdash.store import CachedProvider, ChainStore

STATIC = Path(__file__).resolve().parents[1] / "gexdash" / "static"
NODE = shutil.which("node")

TRADE = date(2026, 11, 27)        # a Friday
TODAY = date(2026, 11, 30)        # the Monday after, before its settlement

SETTLEMENT = """Product,Symbol,Expiration Date,Price
VX,VX48/Z6,2026-12-01,22.8402
VX,VX/Z6,2026-12-16,22.8402
VX,VX/F7,2027-01-20,22.7857
VX,VX/G7,2027-02-17,22.8146
VX,VX/H7,2027-03-17,22.6905
MGTN,MGTN/G7,2027-02-19,498.58
"""

HEAD = "Trade Date,Futures,Open,High,Low,Close,Settle,Change,Total Volume,EFP,Open Interest\n"
HISTORY = {
    "2026-12-16": HEAD + "2026-11-25,Z (Dec 2026),24.10,28.40,24.00,25.35,25.0258,1.0489,183486,1445,176469\n"
                         "2026-11-27,Z (Dec 2026),25.30,25.30,22.75,22.95,22.8402,-2.1856,94399,0,160434\n",
    "2027-01-20": HEAD + "2026-11-25,F (Jan 2027),23.90,26.10,23.80,24.40,24.2921,0.80,90000,0,80000\n"
                         "2026-11-27,F (Jan 2027),24.35,24.40,22.69,22.80,22.7857,-1.5064,48187,0,82674\n",
    # Traded on the 25th, not on the 27th: zeros and placeholder high/low.
    "2027-02-17": HEAD + "2026-11-25,G (Feb 2027),23.80,25.00,23.70,24.14,23.9679,0.6,500,0,40000\n"
                         "2026-11-27,G (Feb 2027),0.0000,16.8000,39.7500,0.0000,22.8146,-1.1533,0,0,40851\n",
    # Not yet rebuilt for the 27th: the overnight lag.
    "2027-03-17": HEAD + "2026-11-25,H (Mar 2027),23.20,24.50,23.10,23.75,23.5523,0.5,9000,0,26000\n",
}


def _ohlc(rows):
    return "DATE,OPEN,HIGH,LOW,CLOSE\n" + "".join(f"{d},{o},{h},{l},{c}\n" for d, o, h, l, c in rows)


def _closes(name, rows):
    return f"DATE,{name}\n" + "".join(f"{d},{c}\n" for d, c in rows)


def _days(n, end=TRADE):
    """``n`` weekdays ending at ``end``, oldest first."""
    out, d = [], end
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return out[::-1]


def _index_files():
    days = _days(1500)
    rng = np.random.default_rng(3)
    files = {}
    for name, base in (("VIX9D", 24.1), ("VIX", 23.81), ("VIX3M", 23.82), ("VIX6M", 25.02), ("VIX1D", 25.55)):
        closes = base * np.exp(np.cumsum(rng.normal(0, 0.03, len(days)))[::-1] * 0)  # flat, then jitter
        closes = closes + rng.normal(0, 1.0, len(days))
        closes[-1] = base
        rows = [(d.strftime("%m/%d/%Y"), f"{c - 0.5:.2f}", f"{c + 1:.2f}", f"{c - 1:.2f}", f"{c:.2f}")
                for d, c in zip(days, closes)]
        files[vix.INDEX_URL.format(name=name)] = _ohlc(rows)
    files[vix.INDEX_URL.format(name="VIXMO")] = _closes("VIXMO", [(d.strftime("%m/%d/%Y"), "24.17") for d in days[-50:]])
    spx = 7000 * np.exp(np.cumsum(rng.normal(0, 0.01, 60)))
    files[vix.INDEX_URL.format(name="SPX")] = _closes("SPX", [(d.strftime("%m/%d/%Y"), f"{c:.2f}") for d, c in zip(days[-60:], spx)])
    return files


class FakeCboe:
    """A ``get`` for CboeFeed that serves canned files and records requests.
    VIX1Y is absent on purpose: its line must degrade, not fail the curve."""

    def __init__(self, files=None, settlements=None):
        self.files = files if files is not None else {
            **{vix.CONTRACT_URL.format(expiry=k): v for k, v in HISTORY.items()}, **_index_files()}
        self.settlements = settlements if settlements is not None else {TRADE.isoformat(): SETTLEMENT}
        self.calls = []

    def __call__(self, url, params=None):
        self.calls.append((url, dict(params or {})))
        if url == vix.SETTLEMENT_URL:
            return self.settlements.get((params or {}).get("dt"), "Product,Symbol,Expiration Date,Price\n")
        if url not in self.files:
            raise vix.CboeUnavailable(f"{url.rsplit('/', 1)[-1]} returned HTTP 403")
        return self.files[url]


def _feed(**kw):
    return vix.CboeFeed(get=FakeCboe(**kw))


# ----------------------------------------------------------------- parsing


def test_settlements_keep_monthly_vx_only_nearest_first():
    cs = vix.parse_settlements(SETTLEMENT)
    assert [c.symbol for c in cs] == ["VX/Z6", "VX/F7", "VX/G7", "VX/H7"]
    assert cs[0].expiry == date(2026, 12, 16) and cs[0].settle == pytest.approx(22.8402)
    assert [(c.month, c.year) for c in cs] == [("Dec", 2026), ("Jan", 2027), ("Feb", 2027), ("Mar", 2027)]


def test_contract_year_crosses_a_decade():
    assert vix.Contract("VX/F0", date(2030, 1, 16), 20.0).year == 2030
    assert vix.Contract("VX/Z9", date(2029, 12, 19), 20.0).year == 2029


def test_untraded_history_row_has_no_prices_only_the_settlement():
    rows = vix.parse_contract_history(HISTORY["2027-02-17"])
    traded, idle = rows
    assert traded.close == pytest.approx(24.14) and traded.volume == 500
    # The placeholder 16.80 high and 39.75 low must not reach the chart.
    assert (idle.open, idle.high, idle.low, idle.close) == (None, None, None, None)
    assert idle.settle == pytest.approx(22.8146) and idle.volume == 0


def test_index_history_reads_both_shapes():
    ohlc = vix.parse_index_history(_ohlc([("11/25/2026", "26.01", "39.70", "25.94", "39.36"),
                                          ("11/27/2026", "25.39", "27.55", "24.20", "25.55")]), "VIX1D")
    assert ohlc.ohlc and ohlc.days[-1] == TRADE and ohlc.close[-1] == pytest.approx(25.55)
    assert ohlc.high[-2] == pytest.approx(39.70)
    close_only = vix.parse_index_history(_closes("VIXMO", [("11/27/2026", "24.17")]), "VIXMO")
    assert not close_only.ohlc and close_only.open[0] == close_only.high[0] == close_only.close[0] == pytest.approx(24.17)


def test_index_history_repairs_or_skips_bad_rows():
    h = vix.parse_index_history(_ohlc([("11/24/2026", "0", "0", "0", "0"),          # no close: skipped
                                       ("bad", "1", "2", "3", "4"),                  # no date: skipped
                                       ("11/25/2026", "0", "20", "26", "25")]))      # bad open, inverted range
    assert len(h) == 1
    assert h.open[0] == pytest.approx(25) and h.low[0] <= 25 <= h.high[0]


def test_index_history_refuses_a_web_page_or_empty_file():
    with pytest.raises(vix.CboeUnavailable):
        vix.parse_index_history("<!DOCTYPE html><html>Attention Required</html>")
    with pytest.raises(vix.CboeUnavailable):
        vix.parse_index_history("DATE,OPEN,HIGH,LOW,CLOSE\n")


# ------------------------------------------------------------ calculations


def test_historical_vol_is_annualised_sample_stdev_in_points():
    close = 100 * np.exp(np.cumsum(np.r_[0, np.tile([0.01, -0.01], 15)]))
    want = np.std(np.diff(np.log(close[-11:])), ddof=1) * np.sqrt(252) * 100
    assert vix.historical_vol(close, 10) == pytest.approx(want)
    assert vix.historical_vol(close[:5], 10) is None


def test_weekly_average_counts_the_week_in_progress():
    # Three full weeks (Mon-Fri) closing 10, 20, 30, then a Monday at 40.
    days = [date(2026, 11, 2) + timedelta(days=w * 7 + d) for w in range(4) for d in range(5)][:16]
    close = np.array([10.0] * 5 + [20.0] * 5 + [30.0] * 5 + [40.0])
    sma = vix.weekly_sma(days, close, weeks=3)
    assert np.isnan(sma[:10]).all()                          # fewer than 3 weeks
    assert sma[14] == pytest.approx((10 + 20 + 30) / 3)      # third week's Friday
    assert sma[15] == pytest.approx((20 + 30 + 40) / 3)      # the new week, so far


# --------------------------------------------------------- term structure


def test_latest_settlement_walks_back_over_weekdays_only():
    fake = FakeCboe()
    day, contracts = vix.latest_settlements(vix.CboeFeed(get=fake), TODAY)
    assert day == TRADE and len(contracts) == 4
    assert [p["dt"] for u, p in fake.calls if u == vix.SETTLEMENT_URL] == ["2026-11-30", "2026-11-27"]


def test_no_settlement_anywhere_is_unavailable():
    with pytest.raises(vix.CboeUnavailable, match="no VX settlements"):
        vix.latest_settlements(_feed(settlements={}), TODAY)


def test_term_structure_points_and_their_sources():
    d = vix.term_structure(_feed(), today=TODAY)
    assert d["available"] and d["trade_date"] == "2026-11-27"
    by = {p["symbol"]: p for p in d["contracts"]}
    z = by["VX/Z6"]
    assert (z["last"], z["last_source"], z["prev_close"], z["volume"]) == (22.95, "trade", 25.35, 94399)
    assert z["change"] == pytest.approx(22.8402 - 25.0258, abs=1e-4)
    assert z["dte"] == (date(2026, 12, 16) - TODAY).days and z["label"] == "Dec 2026"
    # No trade: the settlement, flagged, and no invented OHLC.
    g = by["VX/G7"]
    assert g["last"] == pytest.approx(22.8146) and g["last_source"] == "settle" and g["high"] is None
    # History not yet rebuilt: the settlement file's price, the previous row as previous close.
    h = by["VX/H7"]
    assert h["last_source"] == "settle" and h["history_row"] is False and h["prev_close"] == pytest.approx(23.75)
    notes = " ".join(d["notes"])
    assert "VX/G7 did not trade" in notes and "not yet updated" in notes and "VX/H7" in notes
    assert d["summary"]["m1_m2"] == pytest.approx(22.80 - 22.95) and d["summary"]["front"] == "VX/Z6"
    assert set(d["unavailable"]) == {"bid", "ask"}


def test_index_lines_fall_back_per_line_and_never_fail_the_curve():
    d = vix.term_structure(_feed(), today=TODAY)
    lines = {i["key"]: i for i in d["indexes"]}
    assert lines["VIX"]["source"] == "cboe" and lines["VIX"]["value"] == pytest.approx(23.81)
    assert lines["VIX"]["asof"] == "2026-11-27"
    assert lines["VIXMO"]["value"] == pytest.approx(24.17)          # the close-only file
    assert lines["VIX1Y"]["value"] is None and "403" in lines["VIX1Y"]["reason"]
    assert [h["key"] for h in d["hv"]] == ["HV10", "HV20", "HV30"] and all(h["value"] > 0 for h in d["hv"])


def test_live_quotes_take_over_the_index_lines_and_the_time_gap_is_noted():
    quotes = {"$VIX": {"last": 22.4, "time": "2026-11-30T15:30:00+00:00"},
              "$VIX9D": {"last": 23.0, "time": "2026-11-30T15:30:00+00:00"}}
    d = vix.term_structure(_feed(), quotes=quotes, today=TODAY)
    lines = {i["key"]: i for i in d["indexes"]}
    assert lines["VIX"]["source"] == "schwab" and lines["VIX"]["value"] == 22.4
    assert lines["VIX3M"]["source"] == "cboe"
    assert "mixes two moments" in " ".join(d["notes"])
    assert d["summary"]["m1_vix"] == pytest.approx(22.95 - 22.4)


def test_quotes_from_the_trade_date_need_no_time_note():
    quotes = {"$VIX": {"last": 23.81, "time": "2026-11-27T18:15:00+00:00"}}
    d = vix.term_structure(_feed(), quotes=quotes, today=TODAY)
    assert "mixes two moments" not in " ".join(d["notes"])


# --------------------------------------------------------------- the chart


def test_index_chart_trims_after_computing_on_full_history():
    feed = _feed()
    full = vix.index_chart(feed, "VIX1D", "All")
    three = vix.index_chart(feed, "VIX1D", "3M")
    assert len(three["time"]) < len(full["time"])
    assert three["time"][-1] == full["time"][-1] == "2026-11-27"
    for k in ("open", "high", "low", "close", "rsi", "sma200w"):
        assert len(three[k]) == len(three["time"])
    # Warmed up on the full history: no gap at the left edge of a short range.
    assert three["rsi"][0] is not None and three["sma200w"][0] is not None
    assert three["rsi"][-1] == full["rsi"][-1] and three["last"]["sma200w"] == full["last"]["sma200w"]
    assert three["last"]["close"] == pytest.approx(25.55)


def test_a_newer_live_quote_becomes_todays_candle():
    q = {"last": 21.0, "open": 24.0, "high": 24.5, "low": 20.5, "time": "2026-11-30T16:00:00+00:00"}
    d = vix.index_chart(_feed(), "VIX1D", "1M", quote=q)
    assert d["live"] and d["time"][-1] == "2026-11-30" and d["close"][-1] == 21.0
    assert "Schwab" in d["source"] and d["last"]["change"] == pytest.approx(21.0 - 25.55)


def test_a_quote_from_the_files_last_day_adds_nothing():
    q = {"last": 25.55, "open": 25.39, "high": 27.55, "low": 24.2, "time": "2026-11-27T18:15:00+00:00"}
    d = vix.index_chart(_feed(), "VIX1D", "1M", quote=q)
    assert not d["live"] and d["time"][-1] == "2026-11-27"


def test_short_history_is_said_not_hidden():
    days = _days(30)
    text = _ohlc([(d.strftime("%m/%d/%Y"), "20", "21", "19", "20.5") for d in days])
    d = vix.index_chart(vix.CboeFeed(get=lambda u, p=None: text), "VIX1D", "All")
    assert all(v is None for v in d["sma200w"]) and "short of the 200" in " ".join(d["notes"])


# ----------------------------------------------------------------- the feed


def test_feed_caches_each_file():
    fake = FakeCboe()
    feed = vix.CboeFeed(get=fake)
    url = vix.INDEX_URL.format(name="VIX")
    feed.text(url); feed.text(url)
    assert sum(1 for u, _ in fake.calls if u == url) == 1


@pytest.mark.parametrize("status,body,match", [
    (403, "<!DOCTYPE html><title>Attention Required! | Cloudflare</title>", "HTTP 403"),
    (200, "<!DOCTYPE html><title>Just a moment...</title>", "web page"),
])
def test_feed_refuses_challenge_pages(status, body, match):
    feed = vix.CboeFeed()
    feed._client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(status, text=body)))
    with pytest.raises(vix.CboeUnavailable, match=match):
        feed.text(vix.INDEX_URL.format(name="VIX"))


def test_feed_follows_the_index_redirect():
    def handler(req):
        if req.url.host == "cdn.cboe.com":
            return httpx.Response(307, headers={"location": str(req.url).replace("cdn.cboe.com", "cdn-api.cboe.com")})
        return httpx.Response(200, text="DATE,VIXMO\n11/27/2026,24.17\n")
    feed = vix.CboeFeed()
    feed._client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    assert "24.17" in feed.text(vix.INDEX_URL.format(name="VIXMO"))


# ---------------------------------------------------------------- endpoints


class Quoting(MockProvider):
    """A provider with live quotes, as Schwab is."""

    def get_quotes(self, symbols):
        return {s: {"last": 22.4, "open": 24.0, "high": 24.5, "low": 22.0, "time": "2026-11-30T15:30:00+00:00"}
                for s in symbols if s in ("$VIX", "$VIX1D")}


@pytest.fixture
def client(tmp_path, monkeypatch):
    # The endpoints take no date, and the settlement search looks back only a
    # week, so the fixture files go stale without this.
    monkeypatch.setattr(vix, "exchange_today", lambda: TODAY)
    set_provider(CachedProvider(MockProvider(), ChainStore(tmp_path / "v.db")))
    set_cboe(_feed())
    with TestClient(app) as c:
        yield c


def test_mock_provider_has_no_live_quotes():
    # Synthetic index levels beside real CBOE futures would be the worst mix.
    assert not isinstance(MockProvider(), QuoteProvider)
    assert isinstance(Quoting(), QuoteProvider)


def test_term_structure_endpoint(client):
    d = client.get("/api/vix/term-structure").json()
    assert d["available"] and len(d["contracts"]) == 4 and d["live_quotes"] is False
    assert all(i["source"] in ("cboe", None) for i in d["indexes"])


def test_term_structure_endpoint_uses_live_quotes(client, tmp_path):
    set_provider(CachedProvider(Quoting(), ChainStore(tmp_path / "q.db")))
    d = client.get("/api/vix/term-structure").json()
    lines = {i["key"]: i for i in d["indexes"]}
    assert d["live_quotes"] and lines["VIX"]["source"] == "schwab" and lines["VIX9D"]["source"] == "cboe"


def test_a_failing_quote_feed_falls_back_to_cboe(client, tmp_path):
    class Timeout(MockProvider):
        def get_quotes(self, symbols):
            raise httpx.ConnectTimeout("timed out")      # not a ProviderError

    set_provider(CachedProvider(Timeout(), ChainStore(tmp_path / "t.db")))
    d = client.get("/api/vix/term-structure").json()
    assert d["available"] and not d["live_quotes"]
    assert {i["key"]: i for i in d["indexes"]}["VIX"]["source"] == "cboe"
    assert any("Live index quotes failed" in n for n in d["notes"])


def test_term_structure_endpoint_reports_cboe_failure_as_unavailable(client):
    set_cboe(_feed(settlements={}))
    r = client.get("/api/vix/term-structure")
    assert r.status_code == 200 and r.json()["available"] is False and "CBOE" in r.json()["reason"]


def test_index_endpoint(client, tmp_path):
    d = client.get("/api/vix/index?symbol=VIX1D&range=3M").json()
    assert d["available"] and d["symbol"] == "VIX1D" and not d["live"]
    set_provider(CachedProvider(Quoting(), ChainStore(tmp_path / "q2.db")))
    assert client.get("/api/vix/index?symbol=VIX1D&range=3M").json()["live"] is True


def test_index_endpoint_validates_and_degrades(client):
    assert client.get("/api/vix/index?symbol=SPX").status_code == 400
    assert client.get("/api/vix/index?range=10Y").status_code == 400
    set_cboe(vix.CboeFeed(get=lambda u, p=None: (_ for _ in ()).throw(vix.CboeUnavailable("HTTP 403"))))
    d = client.get("/api/vix/index?symbol=VIX").json()
    assert d["available"] is False and "403" in d["reason"]


def test_importing_the_server_builds_no_cboe_client():
    import gexdash.server as server
    feed = vix.CboeFeed()
    assert feed._client is None and (server._cboe is None or isinstance(server._cboe, vix.CboeFeed))


# --------------------------------------------------------------- vix.js


def run_js(checks: str) -> None:
    if not NODE:
        pytest.skip("node is not installed")
    script = (STATIC / "vix.js").read_text() + """
const eq = (got, want, what) => {
  if (JSON.stringify(got) !== JSON.stringify(want))
    throw new Error(`${what}: got ${JSON.stringify(got)}, want ${JSON.stringify(want)}`);
};
""" + checks + '\nconsole.log("ok");\n'
    r = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr or r.stdout


def test_js_axis_steps_and_ticks():
    run_js("""
eq(vixNiceStep(0.35, 7), 0.05, "a VIX curve's span"); eq(vixNiceStep(0.4, 7), 0.1, "rounded up, never down");
eq(vixNiceStep(55, 8), 10, "a VIX1D chart's span");
eq(vixDecimals(0.05), 2, "decimals for 0.05"); eq(vixDecimals(2.5), 1, "for 2.5"); eq(vixDecimals(10), 0, "for 10");
eq(vixTicks(22.6, 23.0, 0.1).map((v) => v.toFixed(1)), ["22.6", "22.7", "22.8", "22.9", "23.0"], "ticks hit both ends");
eq(vixTicks(-0.1, 0.1, 0.1).map(String), ["-0.1", "0", "0.1"], "no -0");
""")


def test_js_labels_are_spread_apart_inside_the_plot():
    run_js("""
const out = vixSpread([100, 102, 101, 300], 12, 20, 280);
eq(out.length, 4, "one position per label");
const sorted = [...out].sort((a, b) => a - b);
for (let i = 1; i < sorted.length; i++) if (sorted[i] - sorted[i - 1] < 12 - 1e-9) throw new Error("labels overlap: " + out);
eq(out[3], 280, "a label past the bottom is pulled inside");
eq(out[0], 100, "the first of a cluster keeps its place");
""")
