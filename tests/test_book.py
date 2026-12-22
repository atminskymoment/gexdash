"""The best bid and ask with their sizes: Schwab's two books, whether the
market is open for them, ``/api/quote`` and the Chart view's legend row.

The quote shapes are Schwab's live answers of 2026-12-22 at 17:15 ET, in
after-hours trading, trimmed to the fields used.
"""

from __future__ import annotations

import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from gexdash import instruments, server
from gexdash.providers.base import ProviderError
from gexdash.providers.mock import MockProvider
from gexdash.providers.schwab import BOOK_FRESH_SECONDS, SchwabProvider, _equity_sessions, _newest_book, book_state
from gexdash.server import app, set_provider
from gexdash.store import CachedProvider, ChainStore
from gexdash.technicals import ET

QQQ, ES, SPX = instruments.get("QQQ"), instruments.get("ES"), instruments.get("SPX")
STATIC = Path(__file__).resolve().parents[1] / "gexdash" / "static"
NODE = shutil.which("node")


def _ms(*when) -> int:
    return int(datetime(*when, tzinfo=ET).timestamp() * 1000)


NOW = _ms(2026, 12, 22, 17, 15, 31)

QQQ_NODE = {
    "assetMainType": "EQUITY",
    "quote": {"bidPrice": 670.13, "bidSize": 80, "bidTime": _ms(2026, 12, 22, 17, 15, 30),
              "askPrice": 670.17, "askSize": 280, "askTime": _ms(2026, 12, 22, 17, 15, 30),
              "quoteTime": _ms(2026, 12, 22, 17, 15, 30), "lastPrice": 670.1366,
              "tradeTime": _ms(2026, 12, 22, 17, 15, 31), "securityStatus": "Normal"},
    # The overnight session's book, still as it stood at 03:59:59.
    "extended": {"bidPrice": 670.97, "bidSize": 200, "askPrice": 671.04, "askSize": 80,
                 "quoteTime": _ms(2026, 12, 22, 3, 59, 59), "lastPrice": 670.98,
                 "tradeTime": _ms(2026, 12, 22, 3, 59, 56)},
}
ES_NODE = {
    "assetMainType": "FUTURE",
    "quote": {"bidPrice": 7390.25, "bidSize": 2, "bidTime": _ms(2026, 12, 22, 17),
              "askPrice": 7390.75, "askSize": 1, "askTime": _ms(2026, 12, 22, 17),
              "quoteTime": _ms(2026, 12, 22, 17), "quotedInSession": False, "securityStatus": "Closed"},
}
SPX_NODE = {"assetMainType": "INDEX",
            "quote": {"lastPrice": 7318.07, "tradeTime": _ms(2026, 12, 22, 16, 20), "securityStatus": "Closed"}}


def _hours(day: str, pre=("07:00", "09:30"), regular=("09:30", "16:00"), post=("16:00", "20:00")) -> dict:
    span = lambda a, b: [{"start": f"{day}T{a}:00-05:00", "end": f"{day}T{b}:00-05:00"}]
    return {"equity": {"EQ": {"date": day, "marketType": "EQUITY", "product": "EQ", "isOpen": True,
                              "sessionHours": {"preMarket": span(*pre), "regularMarket": span(*regular),
                                               "postMarket": span(*post)}}}}


HOLIDAY = {"equity": {"equity": {"date": "2026-12-25", "marketType": "EQUITY", "product": "equity", "isOpen": False}}}


def _schwab(quotes: dict, markets=None):
    """A SchwabProvider answering /quotes with ``quotes`` and /markets with
    ``markets`` (a dict, or an exception to raise). Records each call."""
    p = SchwabProvider.__new__(SchwabProvider)
    p.calls = []

    def get(path, params):
        p.calls.append(path)
        if path == "/markets":
            if isinstance(markets, Exception):
                raise markets
            return markets if markets is not None else _hours(params["date"])
        return quotes

    p._get = get
    return p


# ----------------------------------------------------------------------
# The two books
# ----------------------------------------------------------------------


def test_the_book_is_the_block_that_quoted_last():
    """At 17:15 the after-hours book is in ``quote``; ``extended`` holds the
    overnight session's, which stopped at 03:59:59."""
    book = _newest_book(QQQ_NODE)
    assert book == {"bid": 670.13, "ask": 670.17, "bid_size": 80, "ask_size": 280,
                    "at_ms": _ms(2026, 12, 22, 17, 15, 30), "overnight": False}
    night = {**QQQ_NODE, "extended": {**QQQ_NODE["extended"], "quoteTime": _ms(2026, 12, 22, 21, 0, 5)}}
    assert _newest_book(night) | {} == {"bid": 670.97, "ask": 671.04, "bid_size": 200, "ask_size": 80,
                                       "at_ms": _ms(2026, 12, 22, 21, 0, 5), "overnight": True}


def test_an_index_has_no_book_and_a_missing_side_is_none():
    assert _newest_book(SPX_NODE) is None
    one_sided = {"quote": {"bidPrice": 0.0, "askPrice": 5.1, "askSize": 300, "quoteTime": 1}}
    assert _newest_book(one_sided) == {"bid": None, "ask": 5.1, "bid_size": None, "ask_size": 300,
                                       "at_ms": 1, "overnight": False}


def test_schwabs_market_hours_give_the_sessions_early_closes_and_holidays():
    assert _equity_sessions(_hours("2026-12-22")) == [
        (_ms(2026, 12, 22, 7), _ms(2026, 12, 22, 9, 30)), (_ms(2026, 12, 22, 9, 30), _ms(2026, 12, 22, 16)),
        (_ms(2026, 12, 22, 16), _ms(2026, 12, 22, 20))]
    early = _equity_sessions(_hours("2026-12-24", regular=("09:30", "13:00"), post=("13:00", "17:00")))
    assert early[-1] == (_ms(2026, 12, 24, 13), _ms(2026, 12, 24, 17))
    assert _equity_sessions(HOLIDAY) == [] and _equity_sessions({}) == []


# ----------------------------------------------------------------------
# Open, closed or halted
# ----------------------------------------------------------------------


def _state(at_ms, now_ms, *, status="Normal", future=False, overnight=False, sessions=None):
    return book_state({"at_ms": at_ms, "overnight": overnight}, status=status, future=future,
                      sessions=sessions, now_ms=now_ms)


def test_an_equity_is_open_inside_the_days_hours_however_old_its_book():
    day = _equity_sessions(_hours("2026-12-22"))
    # A thin stock whose book has not changed for an hour, at 11:00.
    assert _state(_ms(2026, 12, 22, 10), _ms(2026, 12, 22, 11), sessions=day) == "open"
    # After 20:00 its after-hours book is the last one: closed.
    assert _state(_ms(2026, 12, 22, 19, 59, 59), _ms(2026, 12, 22, 20, 5), sessions=day) == "closed"


def test_outside_the_hours_an_equity_is_open_while_its_book_is_changing():
    """04:00-07:00 is not in Schwab's hours, yet ``quote`` is trading."""
    day = _equity_sessions(_hours("2026-12-22"))
    now = _ms(2026, 12, 22, 5)
    assert _state(now - 3000, now, sessions=day) == "open"
    assert _state(now - (BOOK_FRESH_SECONDS + 1) * 1000, now, sessions=day) == "closed"


def test_a_holiday_shows_the_last_book_as_closed():
    """No sessions on 25 December, and the book is the 24th's."""
    assert _state(_ms(2026, 12, 24, 16, 59), _ms(2026, 12, 25, 11), sessions=[]) == "closed"
    # Hours that could not be read: the book's age alone decides.
    assert _state(_ms(2026, 12, 24, 16, 59), _ms(2026, 12, 25, 11), sessions=None) == "closed"


def test_the_overnight_book_is_open_only_while_it_is_changing():
    now = _ms(2026, 12, 22, 21)
    assert _state(now - 2000, now, overnight=True) == "open"
    # Sunday afternoon: the last overnight book is Friday 03:59:59's.
    assert _state(_ms(2026, 12, 18, 3, 59, 59), _ms(2026, 12, 20, 15), overnight=True) == "closed"
    # Schwab may read "Closed" on the regular book overnight; the overnight one is still current.
    assert _state(now - 2000, now, status="Closed", overnight=True) == "open"


def test_futures_go_by_their_own_status_and_a_halt_is_a_halt():
    assert _state(_ms(2026, 12, 22, 17), NOW, status="Closed", future=True) == "closed"
    assert _state(_ms(2026, 12, 22, 3), _ms(2026, 12, 22, 11), status="Normal", future=True) == "open"
    assert _state(NOW - 1000, NOW, status="Halted", sessions=[(0, NOW + 1)]) == "halted"


def test_get_book_answers_with_the_state_and_reads_the_hours_once_a_day():
    p = _schwab({"QQQ": QQQ_NODE})
    book = p.get_book(QQQ, now_ms=NOW)
    assert book["state"] == "open" and book["bid"] == 670.13 and book["ask_size"] == 280
    p.get_book(QQQ, now_ms=NOW + 60_000)
    assert p.calls.count("/markets") == 1
    # After 20:00, with the book unchanged since 19:59:59.
    late = {"QQQ": {**QQQ_NODE, "quote": {**QQQ_NODE["quote"], "quoteTime": _ms(2026, 12, 22, 19, 59, 59),
                                         "bidTime": 0, "askTime": 0}}}
    assert _schwab(late).get_book(QQQ, now_ms=_ms(2026, 12, 22, 22))["state"] == "closed"


def test_get_book_for_futures_and_indexes():
    """/ES comes back as /ESH27 and reads Closed in the 17:00-18:00 break;
    futures never ask for the equity hours. $SPX has no book."""
    p = _schwab({"/ESH27": ES_NODE})
    book = p.get_book(ES, now_ms=NOW)
    assert book["state"] == "closed" and (book["bid"], book["ask"], book["bid_size"]) == (7390.25, 7390.75, 2)
    assert "/markets" not in p.calls
    assert _schwab({"$SPX": SPX_NODE}).get_book(SPX, now_ms=NOW) is None


def test_hours_that_cannot_be_read_fall_back_on_the_books_age_and_are_retried_later():
    p = _schwab({"QQQ": QQQ_NODE}, markets=ProviderError("GET /markets failed [500]"))
    assert p.get_book(QQQ, now_ms=NOW)["state"] == "open"
    p.get_book(QQQ, now_ms=NOW)
    assert p.calls.count("/markets") == 1
    stale = NOW + (BOOK_FRESH_SECONDS + 5) * 1000
    assert p.get_book(QQQ, now_ms=stale)["state"] == "closed"


# ----------------------------------------------------------------------
# /api/quote and the chart payload
# ----------------------------------------------------------------------


class BookProvider(MockProvider):
    """The mock, with a book: QQQ's after-hours one, none for indexes."""

    reads = 0
    fail = False

    def get_book(self, instrument):
        BookProvider.reads += 1
        if BookProvider.fail:
            raise ProviderError("GET /quotes failed [503]")
        if instrument.quote_symbol.startswith("$"):
            return None
        return {**_newest_book(QQQ_NODE), "state": "open"}


@pytest.fixture
def client(tmp_path):
    BookProvider.reads, BookProvider.fail = 0, False
    set_provider(CachedProvider(BookProvider(), ChainStore(tmp_path / "t.db")))
    with TestClient(app) as c:
        yield c


def test_api_quote_serves_the_book_and_shares_a_read(client):
    q = client.get("/api/quote?symbol=QQQ").json()
    assert q == {"symbol": "QQQ", "available": True, "bid": 670.13, "ask": 670.17, "bid_size": 80,
                 "ask_size": 280, "overnight": False, "state": "open", "time": "2026-12-22T22:15:30+00:00"}
    client.get("/api/quote?symbol=QQQ")
    assert BookProvider.reads == 1
    spx = client.get("/api/quote?symbol=SPX").json()
    assert spx["available"] is False and "no bid or ask for $SPX" in spx["reason"] and "error" not in spx
    assert client.get("/api/quote?symbol=NOPE!").status_code == 404


def test_a_failed_read_is_marked_so_the_chart_keeps_its_book(client):
    BookProvider.fail = True
    q = client.get("/api/quote?symbol=QQQ").json()
    assert q["available"] is False and q["error"] is True and "503" in q["reason"]


def test_the_chart_payload_carries_the_book(client):
    d = client.get("/api/technicals?symbol=QQQ&range=1Y&interval=1D").json()
    assert d["available"] and d["book"]["bid"] == 670.13 and d["book"]["state"] == "open"


def test_without_a_book_the_reason_says_so(tmp_path):
    set_provider(CachedProvider(MockProvider(), ChainStore(tmp_path / "t.db")))
    with TestClient(app) as c:
        q = c.get("/api/quote?symbol=QQQ").json()
    assert q == {"symbol": "QQQ", "available": False, "reason": "the mock provider has no bid or ask"}
    server._book_cache.clear()


# ----------------------------------------------------------------------
# The legend row (static/technicals.js)
# ----------------------------------------------------------------------


def run_js(checks: str) -> None:
    if not NODE:
        pytest.skip("node is not installed")
    script = "".join((STATIC / f).read_text() for f in ("tz.js", "technicals.js")) + """
const eq = (got, want, what) => {
  if (JSON.stringify(got) !== JSON.stringify(want))
    throw new Error(`${what}: got ${JSON.stringify(got)}, want ${JSON.stringify(want)}`);
};
const ok = (cond, what) => { if (!cond) throw new Error(what); };
const text = (html) => html.replace(/<[^>]+>/g, "");
const B = (o) => ({ symbol: "QQQ", available: true, bid: 670.13, ask: 670.17, bid_size: 80, ask_size: 1280,
                    overnight: false, state: "open", time: "2026-12-22T22:15:30+00:00", ...o });
""" + checks + '\nconsole.log("ok");\n'
    r = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr or r.stdout


def test_js_the_row_reads_bid_and_ask_with_their_sizes():
    run_js("""
const row = techBookRow(B({}));
eq(text(row), "Bid 670.13 × 80Ask 670.17 × 1,280", "open");
ok(row.includes('class="tl-row tl-book"'), "row class");
eq(techBookRow(B({ available: false })), "", "no book");
eq(techBookRow(null), "", "none yet");
eq(text(techBookRow(B({ bid: null, bid_size: null }))), "Bid — × —Ask 670.17 × 1,280", "one side");
""")


def test_js_a_book_that_is_not_current_says_market_closed_and_when_it_was_quoted():
    run_js("""
eq(text(techBookRow(B({ state: "closed", time: "2026-12-25T00:59:59+00:00" }))),
   "Bid 670.13 × 80Ask 670.17 × 1,280* market closedquoted Thu, Dec 24, 19:59 ET", "closed");
eq(text(techBookRow(B({ state: "halted" }))), "Bid 670.13 × 80Ask 670.17 × 1,280* trading halted", "halted");
eq(text(techBookRow(B({ overnight: true }))), "Bid 670.13 × 80Ask 670.17 × 1,280Overnight", "overnight");
ok(text(techBookRow(B({ failing: true }))).endsWith("not updating"), "failing");
""")


def test_js_a_failed_read_keeps_the_last_book_of_the_same_symbol():
    run_js("""
const err = { symbol: "QQQ", available: false, error: true, reason: "provider error" };
eq(techBookNext(B({}), err), B({ failing: true }), "kept");
eq(techBookNext(B({ symbol: "SPY" }), err), err, "another symbol");
eq(techBookNext(B({}), B({ bid: 1 })).bid, 1, "replaced");
eq(techBookNext(B({}), undefined), null, "a payload without one");
eq(techBookShape(B({})) === techBookShape(B({ bid: 2, ask_size: 5 })), true, "figures only");
eq(techBookShape(B({})) === techBookShape(B({ state: "closed" })), false, "state");
""")


# ----------------------------------------------------------------------
# The legend's detail rows, behind its » button
# ----------------------------------------------------------------------

LEGEND = """
const studLegendItems = () => [], state = { meta: null };
const esc = (v) => String(v).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
const D = { symbol: "QQQ", label: "Invesco QQQ Trust", interval: "1h", session: "eth", prev_close: 669,
            time: ["2026-12-22T21:00:00", "2026-12-22T22:00:00"], open: [670, 670.5], high: [671, 670.6],
            low: [669, 669.2], close: [670.5, 670.2], series: { smma20: [670, 670.1] }, live_bars: [],
            hours: [], params: {}, book: B({}) };
const legend = { hidden: true, classList: { on: null, toggle(c, v) { this.on = v; } } };
const rowsEl = { innerHTML: "", querySelector(sel) { return this.innerHTML.includes('class="tl-more"') ? {} : null; } };
const btn = { hidden: true, dataset: {}, attrs: {}, setAttribute(k, v) { this.attrs[k] = v; } };
const $ = (id) => ({ "tech-legend": legend, "tech-legend-rows": rowsEl, "tech-legend-more": btn })[id];
"""


def test_js_the_indicator_rows_sit_in_the_block_the_button_shows():
    run_js(LEGEND + """
const html = techLegendRows(D, 1);
const more = html.indexOf('<div class="tl-more">');
ok(html.indexOf("tl-head") < html.indexOf("tl-book") && html.indexOf("tl-book") < more, "head, book, then details");
ok(more > 0 && html.slice(more).includes("SMMA 20"), "the line values are details");
tech.layers = Object.fromEntries(Object.keys(tech.layers).map((k) => [k, false]));
ok(!techLegendRows(D, 1).includes("tl-more"), "no lines on: no details block");
""")


def test_js_the_button_shows_only_with_details_and_says_what_it_does():
    run_js(LEGEND + """
techLegendSet(techLegendRows(D, 1));
eq([legend.hidden, btn.hidden, legend.classList.on, btn.attrs["aria-expanded"], btn.dataset.tip],
   [false, false, false, "false", "Show the indicator values"], "closed by default");
tech.legendOpen = true;
techLegendSet(techLegendRows(D, 1));
eq([legend.classList.on, btn.attrs["aria-expanded"], btn.attrs["aria-label"]],
   [true, "true", "Hide the indicator values"], "open");
tech.layers = Object.fromEntries(Object.keys(tech.layers).map((k) => [k, false]));
techLegendSet(techLegendRows(D, 1));
eq(btn.hidden, true, "nothing to show");
techLegendSet("");
eq(legend.hidden, true, "no legend while loading");
""")


def test_the_legend_markup_and_styles_keep_the_button_out_of_the_rewritten_rows():
    html = (STATIC / "index.html").read_text()
    start = html.index('id="tech-legend"')
    assert html.index('id="tech-legend-more"', start) < html.index('id="tech-legend-rows"', start)
    css = (STATIC / "styles.css").read_text()
    assert ".tech-legend:not(.open) .tl-more { display: none; }" in css
    assert ".draw-btn[data-open]::after" in css
