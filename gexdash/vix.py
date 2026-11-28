"""The VIX view: the VX futures term structure beside a VIX-family index chart.

Where each number comes from, and why
-------------------------------------

**VX futures: CBOE's public end-of-day files, the only source that works.**

* cboe.com's own term-structure chart draws from CBOE's delayed-quotes API
  (``cdn.cboe.com/api/global/delayed_quotes/...``), 15 minutes behind. That
  API answers scripted clients with a Cloudflare challenge page, so gexdash
  does not use it.
* Schwab's market-data API does not quote CFE futures. Its instrument search
  lists ``/VXZ26:XCBF``, but ``/quotes`` rejects that and every other spelling
  tried (``/VXZ26``, ``/VX``, ``/VXZ6``).
* What remains are two plain CSV downloads CBOE publishes for anyone:

  - the daily settlement file (``SETTLEMENT_URL``), every listed VX contract
    with its expiry and settlement price, for one trade date;
  - one history file per contract (``CONTRACT_URL``), a row per trade date
    with open, high, low, close (the last trade), settlement, volume and open
    interest. These are rebuilt overnight, so between the settlement and
    about 01:00 ET the newest trade date has a settlement price but no row
    yet. That case is handled: those contracts show the settlement price and
    say so.

  So the curve is end of day. During the session it is the previous
  session's curve, and the payload says which trade date it is.

**Index levels (the VIX, VIX9D, ... lines): Schwab when connected, else CBOE.**
Schwab quotes the whole VIX family live (``$VIX``, ``$VIX9D``, ``$VIX3M``,
``$VIX6M``, ``$VIX1Y``, ``$VIXMO``). Without it, each line is the index's last
close from CBOE's daily history file. Each line carries its own source and
time: a live VIX beside an end-of-day curve is a basis from two different
moments, and the payload notes it when that happens.

**HV10/20/30: realised volatility of the S&P 500**, from CBOE's SPX close
history. Close-to-close log returns, sample standard deviation, annualised
with 252 sessions, in vol points.

**The index chart (VIX1D by default): CBOE's daily history file**, which
covers each index from its launch, with today's candle added from the Schwab
quote while the session runs. Schwab's own daily history is not a usable
fallback: on 2026-11-28 a 10-year daily request for ``$VIX1D`` returned 6
bars. RSI 14 (Wilder) and the 200-week average are computed on the full
history and trimmed to the range shown, so neither has a warm-up edge on
screen.

The 200-week line is the simple average of 200 weekly closes. The week in
progress counts with its latest close, as a weekly line drawn on a daily
chart does. On 2026-11-27 it gives 15.54 for VIX1D, where TradingView
shows 15.56. RSI 14 matches TradingView exactly (51.18). The 200-week gap
most likely comes from the daily closes themselves: TradingView's feed is
not CBOE's official close file.

Nothing here runs at import time: the HTTP client is built on first use.
"""

from __future__ import annotations

import csv
import io
import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Callable

import numpy as np

from .indicators import rsi as _rsi
from .providers.base import ProviderError
from .sessions import EXCHANGE_TZ, exchange_today

__all__ = [
    "CHART_RANGES", "CHART_SYMBOLS", "CboeFeed", "CboeUnavailable", "Contract", "IndexHistory",
    "INDEX_LINES", "QUOTE_SYMBOLS", "Session", "historical_vol", "index_chart", "latest_settlements",
    "parse_contract_history", "parse_index_history", "parse_settlements", "term_structure", "weekly_sma",
]

SETTLEMENT_URL = "https://www.cboe.com/us/futures/market_statistics/settlement/csv"
CONTRACT_URL = "https://cdn.cboe.com/data/us/futures/market_statistics/historical_data/VX/VX_{expiry}.csv"
INDEX_URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/{name}_History.csv"

#: The term-structure chart's index lines, short tenor first:
#: (key, CBOE history file name, Schwab symbol, what it measures).
INDEX_LINES = (
    ("VIX9D", "VIX9D", "$VIX9D", "9-day S&P 500 implied volatility"),
    ("VIX", "VIX", "$VIX", "30-day S&P 500 implied volatility"),
    ("VIX3M", "VIX3M", "$VIX3M", "3-month S&P 500 implied volatility"),
    ("VIX6M", "VIX6M", "$VIX6M", "6-month S&P 500 implied volatility"),
    ("VIX1Y", "VIX1Y", "$VIX1Y", "1-year S&P 500 implied volatility"),
    ("VIXMO", "VIXMO", "$VIXMO", "30-day implied volatility from monthly SPX options only"),
)
#: Realised-volatility windows, in sessions.
HV_WINDOWS = (10, 20, 30)

#: The index chart's symbols: each has an OHLC history file at CBOE.
#: key -> (label, Schwab symbol).
CHART_SYMBOLS = {
    "VIX1D": ("Cboe 1-Day Volatility Index", "$VIX1D"),
    "VIX9D": ("Cboe S&P 500 9-Day Volatility Index", "$VIX9D"),
    "VIX": ("Cboe Volatility Index", "$VIX"),
    "VIX3M": ("Cboe S&P 500 3-Month Volatility Index", "$VIX3M"),
    "VIX6M": ("Cboe S&P 500 6-Month Volatility Index", "$VIX6M"),
}
#: The index chart's ranges, in calendar days back from the last bar (None: all).
CHART_RANGES = {"1M": 31, "3M": 92, "6M": 183, "1Y": 366, "2Y": 731, "5Y": 1827, "All": None}

#: Every Schwab symbol either chart may ask for, for one batched quote call.
QUOTE_SYMBOLS = tuple(dict.fromkeys([s for _, _, s, _ in INDEX_LINES] + [s for _, s in CHART_SYMBOLS.values()]))

#: Said wherever the bid and ask would go: the end-of-day files do not carry them.
UNAVAILABLE = {
    "bid": "CBOE's end-of-day files carry no bid or ask, and its delayed-quotes feed refuses scripted clients",
    "ask": "CBOE's end-of-day files carry no bid or ask, and its delayed-quotes feed refuses scripted clients",
}

#: Monthly VX contracts only: "VX/Z6". Weeklies ("VX48/Z6") barely trade, and
#: their history rows carry placeholder prices (a high of 16.80 and a low of
#: 39.75 on a day with no volume).
_MONTHLY = re.compile(r"^VX/[FGHJKMNQUVXZ]\d$")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
#: How many weekdays back to look for the latest settlement file: covers a
#: long weekend plus a holiday, with room to spare.
_SETTLEMENT_LOOKBACK = 7


class CboeUnavailable(ProviderError):
    """A CBOE file could not be fetched, or did not hold what it should."""


# ---------------------------------------------------------------- fetching


def _short(url: str) -> str:
    """The file name of a CBOE URL, for messages."""
    return url.rsplit("/", 1)[-1]


class CboeFeed:
    """CBOE's public files over HTTP, cached per URL.

    ``get`` replaces the HTTP call (tests pass canned CSV text). The files
    change once a night (history) or once a day (settlements), so ten
    minutes of cache costs nothing in freshness and keeps two open tabs, or
    a 30-second refresh, from re-downloading the same files.
    """

    def __init__(self, get: Callable[[str, dict | None], str] | None = None, ttl: float = 600.0) -> None:
        self._get = get or self._http_get
        self.ttl = ttl
        self._client = None
        self._cache: dict[tuple, tuple[float, str]] = {}
        self._lock = threading.Lock()

    def _http_get(self, url: str, params: dict | None = None) -> str:
        """One GET with a plain client. The index files redirect from
        cdn.cboe.com to cdn-api.cboe.com, so redirects are followed."""
        import httpx

        if self._client is None:
            self._client = httpx.Client(timeout=20.0, follow_redirects=True)
        try:
            resp = self._client.get(url, params=params)
        except httpx.HTTPError as exc:
            raise CboeUnavailable(f"{_short(url)}: {exc}") from None
        if resp.status_code != 200:
            raise CboeUnavailable(f"{_short(url)} returned HTTP {resp.status_code}")
        text = resp.text
        # A challenge or error page arrives as HTML with a 200 now and then.
        if text.lstrip()[:1] == "<":
            raise CboeUnavailable(f"{_short(url)} returned a web page, not a CSV file")
        return text

    def text(self, url: str, params: dict | None = None) -> str:
        """The file's text, from the cache while it is fresh."""
        key = (url, tuple(sorted((params or {}).items())))
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(key)
        if hit and now - hit[0] < self.ttl:
            return hit[1]
        text = self._get(url, params)
        with self._lock:
            self._cache[key] = (now, text)
        return text

    def clear(self) -> None:
        """Drop every cached file."""
        with self._lock:
            self._cache.clear()


# ----------------------------------------------------------------- parsing


def _num(value) -> float | None:
    """A positive price, or None for blank, unparsable or zero (CBOE writes
    0.0000 where a contract did not trade)."""
    try:
        f = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return f if f > 0 and math.isfinite(f) else None


def _int(value) -> int:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return 0


@dataclass(frozen=True)
class Contract:
    """One monthly VX contract from the settlement file."""

    symbol: str          # "VX/Z6"
    expiry: date
    settle: float | None

    @property
    def month(self) -> str:
        """The contract month, from the month code in the symbol ("Z" -> Dec).
        A VX contract expires in its own month, on the Wednesday 30 days
        before the following month's SPX expiry."""
        return _MONTHS["FGHJKMNQUVXZ".index(self.symbol[-2])]

    @property
    def year(self) -> int:
        """The contract year: the symbol's last digit, resolved against the expiry."""
        digit = int(self.symbol[-1])
        year = self.expiry.year - self.expiry.year % 10 + digit
        # A December expiry of a January contract: VX/F7 expiring 2026-12-xx.
        if year < self.expiry.year:
            year += 10
        return year


def parse_settlements(text: str) -> list[Contract]:
    """The monthly VX contracts in a settlement file, nearest expiry first.

    The file lists every CBOE futures product; other products and the
    weekly VX contracts are dropped.
    """
    out = []
    for row in csv.DictReader(io.StringIO(text)):
        if (row.get("Product") or "").strip() != "VX":
            continue
        symbol = (row.get("Symbol") or "").strip()
        if not _MONTHLY.match(symbol):
            continue
        try:
            expiry = date.fromisoformat((row.get("Expiration Date") or "").strip())
        except ValueError:
            continue
        out.append(Contract(symbol, expiry, _num(row.get("Price"))))
    return sorted(out, key=lambda c: c.expiry)


@dataclass(frozen=True)
class Session:
    """One trade date of one contract, from its history file.

    ``open`` to ``close`` are None on a day the contract did not trade: the
    file writes zeros, and sometimes placeholder highs and lows, there.
    """

    day: date
    open: float | None
    high: float | None
    low: float | None
    close: float | None
    settle: float | None
    volume: int
    open_interest: int


def parse_contract_history(text: str) -> list[Session]:
    """A contract's history file, oldest first."""
    out = []
    for row in csv.DictReader(io.StringIO(text)):
        try:
            day = date.fromisoformat((row.get("Trade Date") or "").strip())
        except ValueError:
            continue
        volume = _int(row.get("Total Volume"))
        traded = volume > 0
        o, h, l, c = (_num(row.get(k)) if traded else None for k in ("Open", "High", "Low", "Close"))
        if traded and None not in (o, h, l, c):
            # Keep the bar self-consistent if a field is off.
            h, l = max(h, o, c), min(l, o, c)
        out.append(Session(day, o, h, l, c, _num(row.get("Settle")), volume, _int(row.get("Open Interest"))))
    return sorted(out, key=lambda s: s.day)


@dataclass
class IndexHistory:
    """An index's daily history file. Some files (VIXMO, SPX) hold only a
    close; then ``ohlc`` is False and open, high and low repeat it."""

    name: str
    days: list[date]
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    ohlc: bool

    def __len__(self) -> int:
        return len(self.days)


def parse_index_history(text: str, name: str = "") -> IndexHistory:
    """A CBOE index history file: ``DATE,OPEN,HIGH,LOW,CLOSE`` or ``DATE,<NAME>``.

    Rows with no usable close are skipped. A missing open, high or low takes
    the close, and the high and low are widened to cover the open and close,
    so a row with a bad field still draws as a candle rather than inverted.
    """
    reader = csv.reader(io.StringIO(text))
    header = [h.strip().upper() for h in next(reader, [])]
    if not header or header[0] != "DATE" or len(header) < 2:
        raise CboeUnavailable(f"{name or 'index'} history: unexpected header {header[:5]}")
    ohlc = all(k in header for k in ("OPEN", "HIGH", "LOW", "CLOSE"))
    col = {k: header.index(k) for k in ("OPEN", "HIGH", "LOW", "CLOSE")} if ohlc else None

    days, o, h, l, c = [], [], [], [], []
    for row in reader:
        if len(row) < len(header):
            continue
        try:
            day = datetime.strptime(row[0].strip(), "%m/%d/%Y").date()
        except ValueError:
            continue
        close = _num(row[col["CLOSE"]] if col else row[1])
        if close is None:
            continue
        if col:
            op = _num(row[col["OPEN"]]) or close
            hi = max(_num(row[col["HIGH"]]) or close, op, close)
            lo = min(_num(row[col["LOW"]]) or close, op, close)
        else:
            op = hi = lo = close
        days.append(day); o.append(op); h.append(hi); l.append(lo); c.append(close)
    if not days:
        raise CboeUnavailable(f"{name or 'index'} history file held no rows")
    order = np.argsort(np.array([d.toordinal() for d in days]), kind="stable")
    pick = lambda a: np.asarray(a, dtype=float)[order]  # noqa: E731
    return IndexHistory(name, [days[i] for i in order], pick(o), pick(h), pick(l), pick(c), ohlc)


# ------------------------------------------------------------ calculations


def historical_vol(close: np.ndarray, window: int) -> float | None:
    """Annualised close-to-close volatility of the last ``window`` returns,
    in vol points (sample standard deviation x sqrt(252) x 100)."""
    close = np.asarray(close, dtype=float)
    if len(close) < window + 1:
        return None
    r = np.diff(np.log(close[-(window + 1):]))
    return float(np.std(r, ddof=1) * math.sqrt(252) * 100)


def weekly_sma(days: list[date], close: np.ndarray, weeks: int = 200) -> np.ndarray:
    """The ``weeks``-week simple average of weekly closes, per daily bar.

    Weeks start on Monday. A bar's value averages the previous ``weeks - 1``
    weekly closes and the bar's own close, which is the close of the week so
    far. That is how a weekly line drawn on a daily chart behaves, and it
    makes the last value the one a weekly chart would show today. NaN until
    ``weeks`` weeks of history exist.
    """
    close = np.asarray(close, dtype=float)
    out = np.full(len(close), np.nan)
    if not len(close):
        return out
    mondays = [d - timedelta(days=d.weekday()) for d in days]
    week_ix = np.zeros(len(close), dtype=int)
    week_close: list[float] = []
    for i, m in enumerate(mondays):
        if i and m != mondays[i - 1]:
            week_close.append(close[i - 1])
        week_ix[i] = len(week_close)
    cs = np.concatenate([[0.0], np.cumsum(week_close)])
    for i in range(len(close)):
        w = week_ix[i]                 # completed weeks before this bar's week
        if w + 1 < weeks:
            continue
        out[i] = (cs[w] - cs[w - weeks + 1] + close[i]) / weeks
    return out


def _list(a) -> list:
    """A float array as JSON-safe values: NaN becomes None, the rest 4 dp."""
    return [None if (v is None or v != v) else round(float(v), 4) for v in a]


# --------------------------------------------------------- term structure


def latest_settlements(feed: CboeFeed, today: date | None = None) -> tuple[date, list[Contract]]:
    """The newest settlement file that has VX contracts in it, and its trade date.

    Walks back over weekdays from today: today's file is empty until the
    day's settlement is published, and a holiday has none.
    """
    day = today or exchange_today()
    tried = 0
    while tried < _SETTLEMENT_LOOKBACK:
        if day.weekday() < 5:
            tried += 1
            contracts = parse_settlements(feed.text(SETTLEMENT_URL, {"dt": day.isoformat()}))
            if contracts:
                return day, contracts
        day -= timedelta(days=1)
    raise CboeUnavailable(
        f"no VX settlements in CBOE's settlement files for the last {_SETTLEMENT_LOOKBACK} weekdays")


def _point(c: Contract, trade_date: date, hist: list[Session] | None, today: date) -> dict:
    """One contract on the curve."""
    row = next((s for s in reversed(hist or []) if s.day == trade_date), None)
    prior = [s for s in (hist or []) if s.day < trade_date]
    prev = prior[-1] if prior else None
    settle = c.settle if c.settle is not None else (row.settle if row else None)
    last = row.close if row else None
    return {
        "symbol": c.symbol,
        "month": c.month,
        "year": c.year,
        "label": f"{c.month} {c.year}",
        "expiry": c.expiry.isoformat(),
        "dte": (c.expiry - today).days,
        # The final trade of the day. With no trade (or no row yet), the
        # curve uses the settlement price, and `last_source` says so.
        "last": last if last is not None else settle,
        "last_source": "trade" if last is not None else ("settle" if settle is not None else None),
        "open": row.open if row else None,
        "high": row.high if row else None,
        "low": row.low if row else None,
        "settle": settle,
        "prev_close": prev.close if prev else None,
        "prev_settle": prev.settle if prev else None,
        "change": round(settle - prev.settle, 4) if (settle is not None and prev and prev.settle is not None) else None,
        "volume": row.volume if row else None,
        "open_interest": row.open_interest if row else None,
        "history_row": row is not None,
    }


def _index_level(feed: CboeFeed, key: str, name: str, schwab: str, what: str, quotes: dict) -> dict:
    """One index line: the live Schwab quote if there is one, else CBOE's last close."""
    base = {"key": key, "label": key, "what": what}
    q = quotes.get(schwab)
    if q and q.get("last"):
        return {**base, "value": q["last"], "source": "schwab", "asof": q.get("time")}
    try:
        h = parse_index_history(feed.text(INDEX_URL.format(name=name)), name)
    except CboeUnavailable as exc:
        return {**base, "value": None, "source": None, "asof": None, "reason": str(exc)}
    return {**base, "value": round(float(h.close[-1]), 4), "source": "cboe", "asof": h.days[-1].isoformat()}


def term_structure(feed: CboeFeed, *, quotes: dict | None = None, today: date | None = None) -> dict:
    """The term-structure payload: every monthly VX contract on the latest
    trade date, the index lines and HV10/20/30, with sources and notes.

    ``quotes`` maps Schwab symbols to ``{"last", "time", ...}`` (see
    ``SchwabProvider.get_quotes``); without it every line is CBOE's.
    Raises :class:`CboeUnavailable` only when no settlement file can be read;
    a contract or index file that fails costs that item, with a note.
    """
    quotes = quotes or {}
    today = today or exchange_today()
    trade_date, contracts = latest_settlements(feed, today)
    notes: list[str] = []

    def history(c: Contract):
        try:
            return parse_contract_history(feed.text(CONTRACT_URL.format(expiry=c.expiry.isoformat())))
        except CboeUnavailable as exc:
            notes.append(f"{c.symbol}: {exc}; its point is the settlement price.")
            return None

    with ThreadPoolExecutor(max_workers=6) as pool:
        histories = list(pool.map(history, contracts))
    points = [_point(c, trade_date, h, today) for c, h in zip(contracts, histories)]

    lagging = [p["symbol"] for p, h in zip(points, histories) if h is not None and not p["history_row"]]
    if lagging:
        notes.append(f"CBOE's per-contract files are not yet updated for {trade_date:%b %-d}, so "
                     f"{', '.join(lagging)} show the settlement price, without the day's trades.")
    untraded = [p["symbol"] for p in points if p["history_row"] and p["last_source"] == "settle"]
    if untraded:
        notes.append(f"{', '.join(untraded)} did not trade on {trade_date:%b %-d}: "
                     "the point is the settlement price.")

    with ThreadPoolExecutor(max_workers=6) as pool:
        indexes = list(pool.map(lambda spec: _index_level(feed, *spec, quotes), INDEX_LINES))

    hv = []
    try:
        spx = parse_index_history(feed.text(INDEX_URL.format(name="SPX")), "SPX")
        for n in HV_WINDOWS:
            v = historical_vol(spx.close, n)
            hv.append({"key": f"HV{n}", "label": f"HV{n}", "days": n,
                       "value": round(v, 4) if v is not None else None,
                       "what": f"S&P 500 realised volatility, last {n} sessions",
                       "source": "cboe", "asof": spx.days[-1].isoformat()})
    except CboeUnavailable as exc:
        notes.append(f"HV10/20/30 unavailable: {exc}")

    live = [i for i in indexes if i.get("source") == "schwab"]
    if live:
        stamp = live[0].get("asof")
        when = datetime.fromisoformat(stamp).astimezone(EXCHANGE_TZ).date() if stamp else None
        if when and when > trade_date:
            notes.append(f"The index lines are live (Schwab) and the futures are {trade_date:%b %-d}'s "
                         "close: the gap between them mixes two moments.")

    curve = [p for p in points if p["last"] is not None]
    vix = next((i["value"] for i in indexes if i["key"] == "VIX"), None)
    summary = {
        "front": curve[0]["symbol"] if curve else None,
        "m1": curve[0]["last"] if curve else None,
        "m2": curve[1]["last"] if len(curve) > 1 else None,
        "m1_m2": round(curve[1]["last"] - curve[0]["last"], 4) if len(curve) > 1 else None,
        "m1_m2_pct": round((curve[1]["last"] / curve[0]["last"] - 1) * 100, 3) if len(curve) > 1 else None,
        "m1_vix": round(curve[0]["last"] - vix, 4) if (curve and vix) else None,
        "vix": vix,
    }

    return {
        "available": True,
        "trade_date": trade_date.isoformat(),
        "contracts": points,
        "indexes": indexes,
        "hv": hv,
        "summary": summary,
        "unavailable": UNAVAILABLE,
        "sources": {
            "futures": f"CBOE end-of-day settlement and per-contract files, trade date {trade_date.isoformat()}",
            "indexes": ("Schwab live quotes" if len(live) == len(indexes) else
                        "CBOE daily history files" if not live else
                        "Schwab live quotes, CBOE daily history where Schwab had none"),
            "hv": "CBOE SPX daily history file",
        },
        "notes": notes,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }


# --------------------------------------------------------------- the chart


def _quote_day(q: dict) -> date | None:
    stamp = q.get("time")
    if not stamp:
        return None
    return datetime.fromisoformat(stamp).astimezone(EXCHANGE_TZ).date()


def index_chart(feed: CboeFeed, symbol: str, range_key: str, *, quote: dict | None = None) -> dict:
    """Daily candles for one VIX-family index, with RSI 14 and the 200-week average.

    ``quote`` is the index's Schwab quote, if any: when it is from a newer
    day than CBOE's file, it becomes today's candle (``live``).
    """
    if symbol not in CHART_SYMBOLS:
        raise KeyError(symbol)
    if range_key not in CHART_RANGES:
        raise KeyError(range_key)
    label, schwab = CHART_SYMBOLS[symbol]
    h = parse_index_history(feed.text(INDEX_URL.format(name=symbol)), symbol)
    days = list(h.days)
    o, hi, lo, c = (list(map(float, a)) for a in (h.open, h.high, h.low, h.close))
    notes: list[str] = []

    live = False
    if quote and quote.get("last"):
        qday = _quote_day(quote)
        q_o, q_h, q_l = quote.get("open"), quote.get("high"), quote.get("low")
        if qday and qday > days[-1] and q_o and q_h and q_l:
            last = quote["last"]
            days.append(qday); o.append(q_o); hi.append(max(q_h, q_o, last)); lo.append(min(q_l, q_o, last)); c.append(last)
            live = True
            notes.append(f"The {qday:%b %-d} candle is Schwab's live quote; CBOE's file ends {h.days[-1]:%b %-d}.")

    close = np.asarray(c, dtype=float)
    rsi = _rsi(close, 14)
    sma = weekly_sma(days, close, 200)
    weeks = len({d - timedelta(days=d.weekday()) for d in days})
    if weeks < 200:
        notes.append(f"{symbol} has {weeks} weeks of history, short of the 200 the weekly average needs.")

    span = CHART_RANGES[range_key]
    start = 0
    if span is not None:
        first = days[-1] - timedelta(days=span)
        start = next((i for i, d in enumerate(days) if d > first), 0)
    sl = slice(start, None)

    prev = c[-2] if len(c) > 1 else None
    return {
        "available": True,
        "symbol": symbol,
        "label": label,
        "range": range_key,
        "interval": "1D",
        "time": [d.isoformat() for d in days[sl]],
        "open": _list(o[sl]),
        "high": _list(hi[sl]),
        "low": _list(lo[sl]),
        "close": _list(c[sl]),
        "rsi": _list(rsi[sl]),
        "sma200w": _list(sma[sl]),
        "live": live,
        "last": {
            "time": days[-1].isoformat(),
            "close": c[-1],
            "change": round(c[-1] - prev, 4) if prev else None,
            "change_pct": round((c[-1] / prev - 1) * 100, 3) if prev else None,
            "rsi": None if rsi[-1] != rsi[-1] else round(float(rsi[-1]), 4),
            "sma200w": None if sma[-1] != sma[-1] else round(float(sma[-1]), 4),
        },
        "history": {"first": h.days[0].isoformat(), "last": h.days[-1].isoformat(), "weeks": weeks},
        "source": "CBOE daily history file" + (", today's candle from Schwab" if live else ""),
        "ranges": list(CHART_RANGES),
        "symbols": [{"key": k, "label": v[0]} for k, v in CHART_SYMBOLS.items()],
        "notes": notes,
    }
