"""FastAPI app serving the tier-A dashboard.

Endpoints
---------
``GET /``                     the dashboard (Terminal, Columns and Chart views)
``GET /connect``              the Schwab connect page
``GET /api/meta``             instruments, families, chart capabilities
``GET /api/symbol``           what a typed ticker resolves to (any symbol, generic specs if unregistered)
``GET /api/exposure``         full exposure surface + levels + diagnostics
``GET /api/spot``             current underlying price
``GET /api/stream``           SSE: spot ticks with the surface recomputed
``POST /api/refresh``         force a fresh chain pull, bypassing the cache
``GET /api/history``          the Terminal's candles + RSI/MACD/ADX, 1-minute to monthly
``GET /api/breadth``          exchange internals: advancing/declining, TICK, TRIN, A/D line
``GET /api/technicals``       the Chart view, 1-minute to weekly: averages, bands, profile,
                              signals, Supertrend, futures roll adjustment

``GET /api/vix/term-structure`` the VIX view: VX futures curve, index lines, HV10/20/30
``GET /api/vix/index``        the VIX view: daily candles of VIX1D (or VIX9D...), RSI 14, 200-week average

``GET /api/gamma/history``    the Gamma History view: net dealer gamma per day, SPX or QQQ
``POST /api/gamma/import``    replace a symbol's imported gamma history with a CSV

``GET /api/pbars/scan``       the P-Bars view: open p-bars of QQQ, SPY, the Nasdaq-100 top 25 and the Dow 30
``GET /api/pbars/history``    every stored p-bar and what became of it
``GET /api/health``           whether the server and its database answer

``astro=true`` on either chart endpoint adds the lunar-solar cycle (``cycles.py``).
``GET /api/auth/status``      Schwab token state; ``POST /api/auth/exchange`` and
                              ``POST /api/auth/logout`` complete or drop it

``docs/api.md`` documents each one; ``/api/docs`` serves the OpenAPI view.

The split matters and mirrors the tier-A architecture: the *chain* is pulled
once a day because open interest is an OCC once-daily figure, while *spot*
streams. Every spot tick re-prices the cached chain -- that is what makes the
whole surface live without a live OI feed, which does not exist at any price.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import asdict
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import (
    autosave, db, cycles, exposure, futures, gamma, instruments, interpretation, livetail, pbars, pbarscan, playbook,
    studies, technicals, vix,
)
from .exposure import EXPIRY_WINDOWS, ExposureConfig
from .providers import build_provider
from .sessions import EXCHANGE_TZ, market_phase, trim_sessions
from .breadth import FAMILY_EXCHANGE, symbols_for_family
from .history import capability_matrix, resolve as resolve_plan
from .providers.base import (
    BreadthProvider,
    BreadthUnavailable,
    NotAuthenticated,
    PriceHistoryProvider,
    PriceHistoryUnavailable,
    ProviderError,
    QuoteProvider,
)
from .store import CachedProvider, ChainStore, _has_open_interest

STATIC_DIR = Path(__file__).parent / "static"

#: How often to look for option chains that are due to be saved.
_AUTOSAVE_SECONDS = 60.0
_saver = autosave.ChainSaver()


async def _autosave_loop() -> None:
    while True:
        await asyncio.sleep(_AUTOSAVE_SECONDS)
        if autosave.slot(datetime.now(timezone.utc)) is None or not autosave.symbols():
            continue
        try:
            await asyncio.to_thread(_saver.run, get_provider())
        except Exception as exc:        # a full disk today must not end tomorrow's
            autosave.log.warning("Option chains not saved: %s", str(exc)[:200])


async def _prepare_database() -> None:
    """With Postgres configured: connect, migrate, and the first time copy a
    local install in (db.ensure_ready). Retried for a minute, since a
    database starting alongside the server may not answer yet."""
    for attempt in range(12):
        try:
            copied = await asyncio.to_thread(db.ensure_ready)
        except Exception as exc:
            autosave.log.warning("Postgres not ready (%s): %s", db.redact(db.database_url()), str(exc)[:200])
            await asyncio.sleep(5)
            continue
        autosave.log.info("Storing data in Postgres at %s", db.redact(db.database_url()))
        if copied is not None:
            autosave.log.info("Copied in from %s: %s", copied["home"], json.dumps(
                {k: v for k, v in copied.items() if k != "home"}))
        return
    autosave.log.error("Postgres did not answer; requests that need stored data will fail until it does.")


@asynccontextmanager
async def _lifespan(_: FastAPI):
    """Get the database ready, then save the day's option chains
    (autosave.py) for as long as the server runs."""
    if db.database_url():
        await _prepare_database()
    task = asyncio.create_task(_autosave_loop())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(title="gexdash", version="0.1.0", docs_url="/api/docs", lifespan=_lifespan)

_lock = asyncio.Lock()
_provider: CachedProvider | None = None


def get_provider() -> CachedProvider:
    """Lazily construct the provider.

    Deliberately not built at import time: the store (``db.open_store``:
    Postgres, or SQLite under ``GEXDASH_HOME``) connects or creates files, so
    constructing it on import means merely importing this module for a test
    writes to the real ``~/.gexdash``.
    """
    global _provider
    if _provider is None:
        _provider = CachedProvider(build_provider(), db.open_store())
    return _provider


def set_provider(provider: CachedProvider) -> None:
    """Override the provider (tests, or an alternate data source).

    Invalidates the breadth cache: it is keyed by exchange, not by provider,
    so a swap would otherwise keep serving the previous provider's readings
    until the TTL expired.
    """
    global _provider
    _provider = provider
    _breadth_cache.clear()
    _tech_cache.clear()
    _book_cache.clear()
    livetail.TAPE.clear()
    _vix_quote_cache.clear()
    _play_cache.clear()
    _play_chains.clear()
    _scan_cache.clear()


def _config(
    expiry_window: str,
    dealer_sign: str,
    flip_method: str,
    rate: float,
    div: float,
) -> ExposureConfig:
    """The exposure config for a request.

    Only ``expiry_window`` is validated here (400). An unknown ``dealer_sign``
    fails later, in ``exposure.compute``; an unknown ``flip_method`` is
    treated as ``spot_solve``.
    """
    if expiry_window not in EXPIRY_WINDOWS:
        raise HTTPException(400, f"expiry_window must be one of {sorted(EXPIRY_WINDOWS)}")
    return ExposureConfig(
        expiry_window=expiry_window,
        dealer_sign=dealer_sign,  # type: ignore[arg-type]
        flip_method=flip_method,  # type: ignore[arg-type]
        risk_free_rate=rate,
        dividend_yield=div,
    )


def _resolve(symbol: str):
    """The instrument for ``symbol``, or a 404 for a malformed one.

    Any well-formed symbol resolves (``instruments.resolve``): a registered
    one to its verified spec, anything else to stated generic specs. Whether
    the provider actually has it is the provider's answer, given where the
    data would have been.
    """
    try:
        return instruments.resolve(symbol)
    except KeyError as exc:
        raise HTTPException(404, exc.args[0] if exc.args else str(exc)) from None


def _require_exposure(inst) -> None:
    """422 for an instrument whose exposure cannot be computed (a typed
    future: its multiplier is unknown). Checked before any work, and before
    ``/api/stream`` opens, so a refused symbol is one error, not one a tick."""
    if inst.exposure_unavailable:
        raise HTTPException(422, inst.exposure_unavailable)


def _build_payload(inst, cfg: ExposureConfig, *, live_spot: bool = True) -> dict:
    """The ``/api/exposure`` payload, shared with ``/api/stream``.

    Reads the cached chain (expiries up to 60 days out), re-prices it at live
    spot unless ``live_spot`` is False -- keeping the chain's own spot if the
    quote raises ProviderError -- and adds provenance, cache and auth state,
    instrument metadata and the written reading. Blocking; run it in a thread.
    """
    provider = get_provider()
    chain = provider.get_chain(inst, max_dte=60)

    if live_spot:
        try:
            chain = chain.with_spot(provider.get_spot(inst))
        except ProviderError:
            # Fall back to the chain's own underlying print rather than
            # failing the request; the UI flags the staleness.
            pass

    result = exposure.compute(chain, cfg)
    payload = result.to_dict()
    payload["provider"] = provider.name
    payload["synthetic"] = bool(chain.meta.get("synthetic"))
    payload["from_cache"] = bool(chain.meta.get("from_cache"))
    payload["stale"] = bool(chain.meta.get("stale"))
    payload["cache_age_hours"] = chain.meta.get("cache_age_hours")
    # Why the data is degraded, when it is. Distinct from `stale`: a chain can
    # be stale because a refresh failed, or because the refresh succeeded and
    # returned a chain with no open interest in it.
    payload["degraded_reason"] = chain.meta.get("degraded_reason")
    payload["oi_unavailable"] = bool(chain.meta.get("oi_unavailable"))
    payload["server_time"] = datetime.now(timezone.utc).isoformat()
    # Tiles the reference dashboard shows that tier A cannot compute. Sent
    # explicitly so the UI renders them as unavailable rather than blank --
    # an empty box reads as "zero", and a plausible number would be worse.
    payload["unavailable"] = UNAVAILABLE_TILES
    payload["session"] = market_phase()

    # So the dashboard can say "not connected" and link to /connect rather
    # than just showing mock data that looks real.
    source = getattr(provider, "provider", provider)
    auth = getattr(source, "auth", None)
    payload["auth"] = (
        {"provider": provider.name, "needs_login": False}
        if auth is None
        else {
            "provider": provider.name,
            "configured": auth.configured,
            "needs_login": auth.configured and not auth.status().get("authenticated"),
            "refresh_expires_in_days": auth.status().get("refresh_expires_in_days"),
        }
    )
    payload["instrument_meta"] = {
        "key": inst.key,
        "label": inst.label,
        "multiplier": inst.multiplier,
        "model": inst.model,
        "exercise_style": inst.exercise_style,
        "display_strikes": inst.display_strikes,
        # A typed symbol's strikes come from its chain; there is no spec step.
        "strike_step": None if inst.generic else inst.strike_step,
        "note": inst.note,
        "generic": inst.generic,
    }
    # Built last: it reads the assembled payload, so what is interpreted is
    # exactly what the client is sent.
    payload["interpretation"] = interpretation.build(payload)
    return payload


#: Metrics from the reference dashboard that a nightly OI snapshot cannot
#: produce, with the reason. Rendered as explicit placeholders.
UNAVAILABLE_TILES = {
    "oi_flow": "needs classified trade prints (tier B)",
    "volume_bias": "needs classified trade prints (tier B)",
    "intraday_oi_change": "OCC publishes OI once daily - no live feed exists",
    "kinetics": "proprietary label - define your own thresholds (tier D)",
    "dealer_regime": "proprietary label - define your own thresholds (tier D)",
    "zone_state": "proprietary label - define your own thresholds (tier D)",
    "speed_engine": "needs underlying time-and-sales (tier C)",
    "king_maker": "proprietary label (tier D)",
    # Top gainers/losers still needs per-constituent quotes for every index
    # member. Exchange breadth (advancing/declining/TICK/TRIN) does NOT --
    # it comes from the exchange internals symbols and is served by
    # /api/breadth. The two were one tile until the breadth symbols made half
    # of it reachable.
    "movers": "needs per-constituent equity quotes for every index member - a separate feed",
}


def _breadth_source():
    """The underlying provider, unwrapped from CachedProvider."""
    provider = get_provider()
    return getattr(provider, "provider", provider)


#: Server-side breadth cache: {exchange: (fetched_at, payload)}.
#:
#: A client-side timer would not protect the rate limit -- two open tabs
#: double the request rate, and the timer lives in the browser. Breadth moves
#: over minutes, so every client is served from one cached reading.
_BREADTH_TTL_SECONDS = 60.0
_breadth_cache: dict[str, tuple[float, dict]] = {}


@app.get("/api/exposure")
async def api_exposure(
    symbol: str = Query("SPX"),
    expiry_window: str = Query("30dte"),
    dealer_sign: str = Query("long_calls_short_puts"),
    flip_method: str = Query("spot_solve"),
    rate: float = Query(0.042),
    div: float | None = Query(None, description="dividend yield; omit to use the instrument default"),
):
    """Full exposure surface for one instrument, with levels, regime and a written reading.

    The cached chain snapshot (refetched once it is 12 hours old; expiries up to 60 days out) is
    re-priced at a fresh spot quote, or at the chain's own underlying price if the provider returns an
    error for the quote. `expiry_window` picks which of those expiries count, so `all` means all within
    60 days; `dealer_sign` is the assumed dealer positioning; `flip_method` is how the gamma flip is
    located; `rate` and `div` are pricing inputs (omit `div` to use the instrument's own dividend
    yield). The active choices are echoed in `diagnostics`.

    Per-strike arrays are aligned with `strikes`. Units: GEX $ delta per +1% spot, DEX $ delta, VANX
    $ delta per vol point, CEX $ delta per day, VEX $ P&L per vol point, THEX $ P&L per day.
    `stale` and `degraded_reason` say when the chain is not a clean current fetch; with
    `oi_unavailable` the exposure figures must be shown as unavailable, not as zero.

    Errors: 400 unknown `expiry_window`; 404 unknown `symbol`; 422 no live contracts in the window
    (or an unknown `dealer_sign`); 502 provider failure with no cached chain to fall back on.
    """
    inst = _resolve(symbol)
    _require_exposure(inst)
    cfg = _config(expiry_window, dealer_sign, flip_method, rate, div)
    async with _lock:
        try:
            return await asyncio.to_thread(_build_payload, inst, cfg)
        except ProviderError as exc:
            raise HTTPException(502, f"provider error: {exc}") from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None


@app.get("/api/spot")
async def api_spot(symbol: str = Query("SPX")):
    """Current underlying price, straight from the provider (spot is never cached).

    Returns `symbol`, `spot` and `time` (server time, UTC). 404 unknown `symbol`; 502 provider error.
    """
    inst = _resolve(symbol)
    try:
        spot = await asyncio.to_thread(get_provider().get_spot, inst)
    except ProviderError as exc:
        raise HTTPException(502, f"provider error: {exc}") from None
    return {"symbol": inst.key, "spot": spot, "time": datetime.now(timezone.utc).isoformat()}


@app.post("/api/refresh")
async def api_refresh(symbol: str = Query("SPX")):
    """Force a chain pull, bypassing the 12-hour cache and the empty-chain retry back-off.

    Rarely needed, since open interest changes once a day. If the pull fails or comes back without
    open interest, the last good snapshot stays in service and is what this summarises: `fetched_at`
    says which chain is now being served. 404 unknown `symbol`; 502 provider failure with no snapshot
    to fall back on.
    """
    inst = _resolve(symbol)
    _require_exposure(inst)
    async with _lock:
        try:
            chain = await asyncio.to_thread(get_provider().get_chain, inst, max_dte=60, force=True)
        except ProviderError as exc:
            raise HTTPException(502, f"provider error: {exc}") from None
    return {
        "symbol": inst.key,
        "contracts": len(chain),
        "spot": chain.spot,
        "oi_asof": chain.oi_asof.isoformat() if chain.oi_asof else None,
        "fetched_at": chain.asof.isoformat(),
    }


@app.get("/api/stream")
async def api_stream(
    request: Request,
    symbol: str = Query("SPX"),
    expiry_window: str = Query("30dte"),
    dealer_sign: str = Query("long_calls_short_puts"),
    flip_method: str = Query("spot_solve"),
    rate: float = Query(0.042),
    div: float | None = Query(None, description="dividend yield; omit to use the instrument default"),
    interval: float = Query(2.0, ge=0.25, le=60.0),
    max_events: int = Query(0, ge=0, description="stop after N events; 0 = unbounded"),
):
    """Server-sent events: re-price the cached chain on each spot tick."""
    inst = _resolve(symbol)
    _require_exposure(inst)
    cfg = _config(expiry_window, dealer_sign, flip_method, rate, div)

    async def gen():
        """One ``data:`` frame per tick until the client goes or ``max_events``
        is reached. A failed tick is sent as ``{"error": ...}`` and counted."""
        sent = 0
        while True:
            # Without this the generator outlives its client: a closed tab
            # leaves the loop re-pricing the chain forever, taking _lock on
            # every tick.
            if await request.is_disconnected():
                break
            try:
                async with _lock:
                    payload = await asyncio.to_thread(_build_payload, inst, cfg)
                yield f"data: {json.dumps(payload)}\n\n"
            except Exception as exc:  # keep the stream alive across blips
                yield f"data: {json.dumps({'error': str(exc)})}\n\n"

            sent += 1
            if max_events and sent >= max_events:
                break
            await asyncio.sleep(interval)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/history")
async def api_history(
    symbol: str = Query("SPX"),
    range: str = Query("1D", description="1D 5D 10D 1M 3M 6M YTD 1Y 2Y 5Y 10Y"),
    interval: str = Query("1m", description="1m 5m 10m 15m 30m 1h 2h 4h 1D 1W 1Mo"),
    indicators: bool = Query(True),
    adjust: bool = Query(True, description="futures: adjust for contract changes, as thinkorswim does"),
    astro: bool = Query(False, description="add the lunar-solar cycle, its derivatives, projection and events"),
    # Legacy form, kept so existing callers keep working.
    interval_minutes: int | None = Query(None, deprecated=True),
    lookback_hours: float | None = Query(None, deprecated=True),
):
    """OHLCV bars, optionally with RSI / MACD / ADX.

    Separate from /api/exposure on purpose: bars change on a different
    cadence, and re-sending them on every SSE tick would be waste.

    Returns 200 with ``{"available": false, "reason": ...}`` when the provider
    cannot serve history -- the rest of the dashboard is unaffected.

    ``astro=true`` adds the lunar-solar ``astro`` block, as on
    ``/api/technicals``, indexed like these bars.
    """
    inst = _resolve(symbol)
    provider = get_provider()
    source = getattr(provider, "provider", provider)

    if not isinstance(source, PriceHistoryProvider):
        return {"available": False, "symbol": inst.key,
                "reason": f"the {provider.name} provider does not supply price history"}

    legacy = interval_minutes is not None or lookback_hours is not None
    plan = None
    if not legacy:
        try:
            plan = resolve_plan(range, interval)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    def _fetch():
        if plan is not None:
            return source.get_price_history(inst, plan=plan)
        return source.get_price_history(
            inst, interval_minutes=interval_minutes or 1, lookback_hours=lookback_hours or 7.0
        )

    try:
        bars = await asyncio.to_thread(_fetch)
    except PriceHistoryUnavailable as exc:
        return {"available": False, "symbol": inst.key, "reason": str(exc),
                "plan": plan.to_dict() if plan else None}
    except ProviderError as exc:
        return {"available": False, "symbol": inst.key, "reason": f"provider error: {exc}"}

    # Session-counted ranges: the window over-fetched, keep the last N
    # sessions -- before VWAP, the session range and the indicators see them.
    if plan is not None and plan.sessions:
        bars = trim_sessions(bars, plan.sessions, 6 if inst.is_future else 4)
    rolls: list[dict] = []
    # Only the quarterly equity-index calendar is known (ES, NQ); a typed
    # future such as /CL is served as the feed sends it.
    adjusted = bool(inst.quarterly_rolls and adjust)
    if adjusted:
        bars, rolls = futures.back_adjust(bars)     # a copy; the feed's bars are untouched

    payload = bars.to_dict()
    payload["available"] = True
    payload["symbol"] = inst.key
    payload["synthetic"] = bool((bars.meta or {}).get("synthetic"))
    payload["adjusted"] = adjusted
    payload["rolls"] = rolls
    if plan is not None:
        payload["plan"] = plan.to_dict()
        # The terminal chart shows plan notes, not meta: a futures series
        # served unverified must say so where it is drawn.
        lead = []
        if payload["meta"].get("unverified"):
            lead.append(payload["meta"]["unverified"])
        if inst.quarterly_rolls:
            lead.append(futures.adjust_note(inst.quote_symbol, adjusted=adjusted, rolls=rolls))
        elif inst.is_future:
            lead.append(_UNROLLED_NOTE.format(symbol=inst.quote_symbol))
        payload["plan"]["notes"] = [*lead, *payload["plan"]["notes"]]

    if indicators and len(bars) > 1:
        from .indicators import compute_all
        payload["indicators"] = await asyncio.to_thread(
            compute_all, bars.high, bars.low, bars.close
        )
    if astro and len(bars):
        from .history import INTERVALS
        served = INTERVALS.get(plan.served_interval_key or plan.interval_key) if plan is not None else None
        kind = served.kind if served else "minute"
        minutes = served.minutes if served else bars.interval_minutes
        payload["astro"] = await _astro_block(inst, source, bar_stamps=bars.time, kind=kind,
                                              minutes=minutes, last_close=float(bars.close[-1]))
    return payload


#: Server-side bar cache for the technical chart, keyed by what was actually
#: fetched: (symbol, frequency type, native frequency, extended hours, days).
#: Each bar size fetches one fixed window, so every range of it is cut from
#: the same request -- 1Y -> 2Y -> 3M on one symbol is one provider call --
#: and 30m, 1h and 4h over the same session share their 30-minute fetch.
_TECH_TTL_SECONDS = 60.0
_tech_cache: dict[tuple, tuple[float, object]] = {}

#: Said wherever a typed future is drawn: its contract changes are steps.
_UNROLLED_NOTE = ("{symbol}: contract changes are not adjusted. gexdash knows the roll calendar "
                  "only for ES and NQ, so each roll may show as a step.")


class _NoBars(Exception):
    """The provider could not serve bars; carries the reason for the payload.
    ``auth`` is true when the reason is the login, which no other symbol
    will get past either."""

    def __init__(self, reason: str, *, auth: bool = False) -> None:
        super().__init__(reason)
        self.auth = auth


async def _tech_bars(inst, source, plan) -> tuple[object, float]:
    """Bars for a plan, from the cache when fresh. Returns (bars, age)."""
    days = round((plan.end - plan.start).total_seconds() / 86400) if plan.start else 0
    key = (inst.key, plan.frequency_type, plan.frequency, plan.extended_hours, days)
    ttl = technicals.INTRADAY_TTL_SECONDS if plan.frequency_type == "minute" else _TECH_TTL_SECONDS
    cached = _tech_cache.get(key)
    now = time.monotonic()
    if cached and now - cached[0] < ttl:
        return cached[1], now - cached[0]
    try:
        bars = await asyncio.to_thread(source.get_price_history, inst, plan=plan)
    except PriceHistoryUnavailable as exc:
        raise _NoBars(str(exc)) from None
    except NotAuthenticated as exc:
        raise _NoBars(str(exc), auth=True) from None
    except ProviderError as exc:
        raise _NoBars(f"provider error: {exc}") from None
    _tech_cache[key] = (now, bars)
    return bars, 0.0


def _read_last_trade(inst, source) -> None:
    """Put the symbol's latest trade on the live tape, at most every few
    seconds (``livetail.MIN_READ_SECONDS``). A provider without
    ``get_last_trade`` (the mock) or a failed read adds nothing: the chart
    then shows what the feed has, as before."""
    read = getattr(source, "get_last_trade", None)
    if read is None or not livetail.TAPE.due(inst.key):
        return
    try:
        trade = read(inst)
    except ProviderError as exc:
        autosave.log.debug("Last trade for %s unavailable: %s", inst.key, exc)
        return
    if trade:
        price, at_ms = trade
        livetail.TAPE.add(inst.key, at_ms, price)


#: Seconds a bid/ask read is shared: the Chart view asks every 2 seconds, in
#: every tab it is open in.
_BOOK_TTL_SECONDS = 1.5
_book_cache: dict[str, tuple[float, dict]] = {}


async def _read_book(inst) -> dict:
    """The best bid and ask for ``inst`` as ``/api/quote`` serves it.

    ``available`` is false, with a ``reason``, when the provider has no
    ``get_book`` (the mock) or quotes no bid or ask (an index); a failed
    read says so in ``error`` too, so the chart keeps the book it has.
    """
    now = time.monotonic()
    hit = _book_cache.get(inst.key)
    if hit and now - hit[0] < _BOOK_TTL_SECONDS:
        return hit[1]
    provider = get_provider()
    source = getattr(provider, "provider", provider)
    read = getattr(source, "get_book", None)
    out: dict = {"symbol": inst.key, "available": False}
    if read is None:
        out["reason"] = f"the {provider.name} provider has no bid or ask"
    else:
        try:
            book = await asyncio.to_thread(read, inst)
        except ProviderError as exc:
            out |= {"reason": f"provider error: {exc}", "error": True}
        else:
            if book is None:
                out["reason"] = f"Schwab quotes no bid or ask for {inst.quote_symbol}"
            else:
                at = book["at_ms"]
                out = {"symbol": inst.key, "available": True,
                       **{k: book[k] for k in ("bid", "ask", "bid_size", "ask_size", "overnight", "state")},
                       "time": datetime.fromtimestamp(at / 1000, tz=timezone.utc).isoformat() if at else None}
    _book_cache[inst.key] = (time.monotonic(), out)
    return out


@app.get("/api/quote")
async def api_quote(symbol: str = Query("QQQ")):
    """Best bid and ask with their sizes, and whether the market is open.

    `state` is `open` while the book is current, `closed` when it is the last one quoted before
    the close, `halted` while trading is halted. `overnight` is true for the overnight session's
    book (20:00-04:00 ET). Sizes are shares, contracts for futures; `time` is when the book was
    quoted (UTC). `available: false` with a `reason` when there is no bid or ask (an index, or the
    mock provider), and with `error: true` when the read failed. Shared for 1.5 s. 404 unknown
    `symbol`.
    """
    return await _read_book(_resolve(symbol))


def _live_note(first_stamp: str, count: int) -> str:
    """The chart note for bars built from the live tape."""
    start = datetime.fromisoformat(first_stamp).replace(tzinfo=timezone.utc).astimezone(EXCHANGE_TZ)
    why = ("Schwab's price history serves the current day's bars only from 07:00 ET, and fills in "
           "20:00-07:00 ET later")
    if count == 1:
        return (f"The bar at {start:%H:%M} ET (faded) is built from Schwab's last-trade quotes: {why}. "
                "It has no volume, and its high and low are only the trades seen at each refresh. "
                "Schwab's own bar replaces it once published.")
    return (f"{count} bars from {start:%H:%M} ET (faded) are built from Schwab's last-trade quotes: {why}. "
            "They have no volume, and their highs and lows are only the trades seen at each refresh. "
            "Schwab's own bars replace them once published.")


async def _astro_block(inst, source, *, bar_stamps, kind: str, minutes: int | None,
                       last_close: float) -> dict:
    """The lunar-solar cycle for one chart (``cycles.py``), or a reason.

    The fit is always on the symbol's daily history, the Chart view's
    10-year fetch, shared through ``_tech_bars`` with the daily chart and the
    intraday 3M/52W levels. Futures are fitted on the raw front-month closes
    with each roll bar's return left out, whatever the chart's own adjust
    toggle says: a contract change is not a return, and every other day's
    return is exact. Back-adjusting first would not help. The additive
    adjustment shifts each older segment by a constant, which rescales every
    earlier return.
    """
    daily_plan, _ = technicals.plan_for("1Y", "1D")
    try:
        daily, _ = await _tech_bars(inst, source, daily_plan)
    except _NoBars as exc:
        return {"available": False, "reason": f"daily history did not load: {exc}"}
    skip: set[int] = set()
    if inst.quarterly_rolls:
        _, rolls = futures.back_adjust(daily)       # positions only; the closes stay raw
        skip = {r["index"] for r in rolls}
    return await asyncio.to_thread(
        cycles.compute, daily.time, daily.close, bar_stamps=bar_stamps, kind=kind,
        minutes=minutes, last_close=last_close, skip=frozenset(skip),
    )


async def _pbars_block(inst, source, *, chart, first: int, iv, adjusted: bool) -> dict:
    """The P-Bars pane for one chart (``pbars.py``), or a reason.

    Found on the 5-minute extended-hours bars the 5-minute chart fetches,
    shared through ``_tech_bars``, then indexed to this chart's bars. Futures
    are adjusted for contract changes when the chart is, so targets sit on
    the same price scale.
    """
    session = "futures" if inst.is_future else "eth"
    plan, _ = technicals.plan_for("5D", "5m", session=session)
    try:
        five, _ = await _tech_bars(inst, source, plan)
    except _NoBars as exc:
        return {"available": False, "reason": f"5-minute history did not load: {exc}"}
    shift = technicals.SESSIONS[session]["date_shift"]

    def work() -> dict:
        series = futures.back_adjust(five)[0] if adjusted else five
        block = pbars.find(series, shift_hours=shift)
        if not adjusted:
            # Adjusted prices move at every contract change, so only raw
            # ones are a record worth keeping.
            _record_pbars(get_provider().store, inst.key, session, block, series)
        block["items"] = pbars.place(
            block["items"], times=chart.time[first:], high=chart.high[first:], low=chart.low[first:],
            kind=iv.kind, minutes=iv.minutes, shift_hours=shift)
        return {"available": True, **block}

    return await asyncio.to_thread(work)


@app.get("/api/technicals")
async def api_technicals(
    symbol: str = Query("QQQ"),
    range: str = Query("1Y", description=" ".join(technicals.TECH_RANGES)),
    interval: str = Query("1D", description=" ".join(technicals.TECH_INTERVALS)),
    session: str = Query("auto", pattern="^(auto|rth|eth)$",
                         description="intraday only: rth (ETF default), eth; futures are always full-session"),
    st_period: int = Query(10, ge=1, le=200, description="Supertrend ATR period"),
    st_mult: float = Query(3.0, gt=0, le=20, description="Supertrend ATR multiplier"),
    adjust: bool = Query(True, description="futures: adjust for contract changes, as thinkorswim does"),
    astro: bool = Query(False, description="add the lunar-solar cycle, its derivatives, projection and events"),
    with_pbars: bool = Query(False, alias="pbars",
                             description="add the p-bars: stray-wick targets, open, closed and expired"),
    studies_ids: str = Query("", alias="studies", max_length=600,
                             description="comma-separated ids of saved user studies (/api/studies) to run"),
):
    """The technical chart: SMMA 20/50/100/200, EMA 9, Bollinger 20/2 and
    20/3, RSI, MACD, volume and volume profile, 3M/52W levels, ranges, the
    gexdash VAMS / BUY-ADD-TRIM-SELL rules and Supertrend, on intraday,
    daily or weekly bars.

    Indicators are computed over more history than is shown -- the feed's
    full history for daily and weekly, the longest range plus ~1,000 bars
    intraday -- and trimmed to ``range`` afterwards, so long averages are
    converged at the left edge (and the payload says where they are not). A
    range the bar size does not offer is replaced by its default, with a
    note. Returns 200 with ``{"available": false, "reason": ...}`` when the
    provider cannot serve bars.

    ``astro=true`` adds an ``astro`` block (``cycles.py``): the lunar-solar
    cycle and its two derivatives per bar, future slots past the last bar
    with the projected path and its highs and lows, and the Moon and Sun
    events in the window. Its rules join ``rules`` and its notes ``notes``.

    ``pbars=true`` adds a ``pbars`` block (``pbars.py``): the stray-wick
    targets found on 5-minute extended-hours bars, each open, closed or
    expired, indexed to these bars. Its rules join ``rules``.

    ``studies=id,id`` adds a ``studies`` list: each saved thinkScript study
    run over the same bars as the built-in indicators (warm-up included,
    contract changes adjusted) and trimmed to the window. A study that cannot
    run carries ``error``; the rest of the chart is unaffected.
    """
    inst = _resolve(symbol)
    iv = technicals.TECH_INTERVALS.get(interval)
    if iv is None:
        raise HTTPException(400, f"unknown interval {interval!r}; known: {list(technicals.TECH_INTERVALS)}")
    if range not in technicals.TECH_RANGES:
        raise HTTPException(400, f"unknown range {range!r}; known: {list(technicals.TECH_RANGES)}")
    notes: list[str] = []
    if range not in iv.ranges:
        notes.append(f"{range} is not offered on {iv.label} bars; showing {iv.default_range}.")
        range = iv.default_range
    kind, session_notes = technicals.session_kind(interval, is_future=inst.is_future, requested=session)
    notes += session_notes
    plan, display_start = technicals.plan_for(range, interval, session=kind)

    provider = get_provider()
    source = getattr(provider, "provider", provider)
    if not isinstance(source, PriceHistoryProvider):
        return {"available": False, "symbol": inst.key,
                "reason": f"the {provider.name} provider does not supply price history"}

    try:
        bars, age = await _tech_bars(inst, source, plan)
    except _NoBars as exc:
        return {"available": False, "symbol": inst.key, "reason": str(exc)}
    # The legend's bid and ask, read while the chart is computed.
    book = asyncio.create_task(_read_book(inst))

    # Trades past what the feed has published (livetail.py): read on every
    # intraday chart of a stock or ETF, so the tape is filling whichever
    # session is on screen, and drawn on extended-hours charts. Futures bars
    # come live from the feed around the clock.
    live = livetail.NONE
    if iv.intraday and not inst.is_future:
        await asyncio.to_thread(_read_last_trade, inst, source)
        if kind == "eth":
            bars, live = livetail.extend(bars, livetail.TAPE.trades(inst.key))

    daily = None
    if iv.intraday:
        if iv.minutes != iv.native:
            bars = await asyncio.to_thread(technicals.aggregate_session, bars, iv.minutes, kind)
        # The 3M/52W levels are daily-bar levels whatever the chart's bar size.
        daily_plan, _ = technicals.plan_for("1Y", "1D")
        try:
            daily, _ = await _tech_bars(inst, source, daily_plan)
        except _NoBars:
            daily = None

    if len(bars) < 2:
        book.cancel()
        return {"available": False, "symbol": inst.key,
                "reason": f"only {len(bars)} bar(s) returned for {inst.key}"}

    # Contract changes: adjusted copies, never the cached series itself. The
    # daily bars behind the intraday 3M/52W levels get the same treatment.
    rolls: list[dict] = []
    adjusted = bool(inst.quarterly_rolls and adjust)
    if adjusted:
        bars, rolls = futures.back_adjust(bars)
        if daily is not None:
            daily, _ = futures.back_adjust(daily)
    elif inst.quarterly_rolls:
        _, rolls = futures.back_adjust(bars)    # positions only: where the series steps

    display_start = technicals.display_start_for(range, bars, session=kind, fallback=display_start)
    params = technicals.TechParams(st_period=st_period, st_mult=st_mult)
    payload = await asyncio.to_thread(
        technicals.compute, bars, display_start=display_start, interval=interval,
        params=params, session=kind, daily=daily,
    )
    meta = bars.meta or {}
    notes += payload["warmup"]["notes"]
    first = payload["warmup"]["bars_before_window"]
    shown = [r for r in rolls if r["index"] >= first]
    if inst.quarterly_rolls:
        # About the rolls on screen; the warm-up's older ones move the long
        # averages' left edge only slightly.
        notes.insert(0, futures.adjust_note(inst.quote_symbol, adjusted=adjusted, rolls=shown))
    elif inst.is_future:
        notes.insert(0, _UNROLLED_NOTE.format(symbol=inst.quote_symbol))
    if inst.generic:
        notes.insert(0, f"{inst.label}: not one of gexdash's registered instruments.")
    if meta.get("unverified"):
        notes.insert(0, meta["unverified"])
    if astro:
        block = await _astro_block(inst, source, bar_stamps=bars.time[first:], kind=iv.kind,
                                   minutes=iv.minutes, last_close=payload["close"][-1])
        payload["astro"] = block
        if block.get("available"):
            notes += block["notes"]
            payload["rules"] = [*payload["rules"], *block["rules"]]
        else:
            notes.append(f"Lunar-solar cycle unavailable: {block.get('reason')}")
    if with_pbars:
        block = await _pbars_block(inst, source, chart=bars, first=first, iv=iv, adjusted=adjusted)
        payload["pbars"] = block
        if block["available"]:
            payload["rules"] = [*payload["rules"], *pbars.RULES]
            if block["since"][:10] > payload["time"][0][:10]:
                notes.append(f"P-Bars start {block['since'][:10]}, with the 5-minute history fetched.")
    study_ids = [s for s in (x.strip() for x in studies_ids.split(",")) if s][:studies.MAX_STUDIES]
    if study_ids:
        payload["studies"] = await asyncio.to_thread(
            studies.evaluate_for_chart, study_ids, bars, first=first,
            aggregation_ms=_aggregation_ms(iv),
        )
    payload["live_bars"] = livetail.live_indices(payload["time"], live, iv.minutes or 0)
    if payload["live_bars"]:
        notes.append(_live_note(payload["time"][payload["live_bars"][0]], len(payload["live_bars"])))
    payload.update({
        "available": True,
        "symbol": inst.key,
        "label": inst.label,
        "future": inst.is_future,
        "quarterly_rolls": inst.quarterly_rolls,
        "generic": inst.generic,
        "range": range,
        "adjusted": adjusted,
        # Contract changes inside the window, indexed like the bars.
        "rolls": [{**r, "i": r["index"] - first} for r in shown],
        "synthetic": bool(meta.get("synthetic")),
        "provider": provider.name,
        "cached_seconds": round(age, 1),
        "notes": notes,
        "plan": plan.to_dict(),
        "caps": technicals.capabilities(),
        "book": await book,
    })
    return payload


# ---------------------------------------------------------------------
# P-Bars scan (pbarscan.py)
# ---------------------------------------------------------------------

#: One scan serves every visit for this long: it is one fetch per stock.
_SCAN_TTL_SECONDS = 120.0
#: A rescan asked for sooner than this gets the last one. Also how long a
#: scan in which some stocks failed is kept: they are asked for again soon.
_SCAN_MIN_SECONDS = 20.0
#: Fetches in flight at once, well inside Schwab's 120 requests a minute.
_SCAN_CONCURRENCY = 6
#: "all" -> (monotonic time, payload, seconds it is kept). A scan with no
#: stock loaded is never kept: after logging in the next visit scans again.
_scan_cache: dict[str, tuple[float, dict, float]] = {}
_scan_lock = asyncio.Lock()


#: How far back a stored open p-bar may have been found and still stand in
#: for a stock whose bars did not load: a p-bar is active for 10 trading days.
_STORED_PBAR_DAYS = 15


def _record_pbars(store, symbol: str, session: str, block: dict, bars) -> None:
    """Keep what ``pbars.find`` found on ``bars`` (``store.save_pbars``).

    Only bars from the first one a p-bar can be found on count as looked at:
    one needs the typical move of the bars before it, so an older p-bar
    stored earlier is not withdrawn just because the window moved past it.
    A failure is logged, never raised: the scan is worth more than its record.
    """
    try:
        first = min(pbars.PBarParams().typical_bars + 1, len(bars) - 1)
        since = str(bars.time[first]) if len(bars) else None
        store.save_pbars(symbol, session, block["items"], price=block["price"], since=since)
    except Exception as exc:
        autosave.log.warning("P-bars for %s not stored: %s", symbol, str(exc)[:200])


def _stored_open_pbars(store, symbol: str) -> list[dict]:
    """``symbol``'s p-bars that were open when last seen, as scan rows marked
    ``stale``; [] when there are none or the store cannot say."""
    since = (datetime.now(timezone.utc) - timedelta(days=_STORED_PBAR_DAYS)).replace(tzinfo=None)
    try:
        stored = store.pbar_history(symbol, session="eth", status="open",
                                    since=since.isoformat(timespec="seconds"))
    except Exception as exc:
        autosave.log.warning("Stored p-bars for %s not read: %s", symbol, str(exc)[:200])
        return []
    return pbarscan.stale_rows(symbol, stored)


async def _scan_failed(out: dict, reason: str, store, *, auth: bool = False) -> dict:
    """A stock whose bars did not load, with its stored open p-bars, if any,
    in their place (``stale``)."""
    stale = await asyncio.to_thread(_stored_open_pbars, store, out["symbol"])
    res = {**out, "ok": False, "reason": reason, "items": stale,
           "stale_as_of": max((r["as_of"] for r in stale), default=None)}
    return {**res, "auth": True} if auth else res


async def _scan_one(symbol: str, source, plan, shift: float, sem: asyncio.Semaphore, store) -> dict:
    """One stock's open p-bars and how its fetch went. Never raises: a stock
    that fails is a row in ``symbols`` with the reason, and the p-bars it
    had open when last seen."""
    out = {"symbol": symbol, "name": pbarscan.names().get(symbol, symbol), "groups": pbarscan.groups_of(symbol)}
    try:
        inst = _resolve(symbol)
        async with sem:
            bars, _ = await _tech_bars(inst, source, plan)
    except HTTPException as exc:
        return await _scan_failed(out, str(exc.detail), store)
    except _NoBars as exc:
        return await _scan_failed(out, str(exc), store, auth=exc.auth)
    except Exception as exc:     # anything else is this stock's failure, not the scan's
        return await _scan_failed(out, f"{type(exc).__name__}: {str(exc)[:200]}", store)
    if len(bars) < 3:
        return await _scan_failed(out, f"only {len(bars)} bar(s) returned", store)
    block = await asyncio.to_thread(pbars.find, bars, shift_hours=shift)
    await asyncio.to_thread(_record_pbars, store, symbol, "eth", block, bars)
    found = pbarscan.rows(symbol, block)
    return {**out, "ok": True, "price": block["price"], "last_bar": str(bars.time[-1]),
            "since": block["since"], "jumpy": block["jumpy"], "open": len(found),
            "synthetic": bool((bars.meta or {}).get("synthetic")), "items": found}


@app.get("/api/pbars/scan")
async def api_pbars_scan(
    refresh: bool = Query(False, description="scan again now, unless the last scan is under 20 seconds old"),
):
    """Every open p-bar of QQQ, SPY, the 25 largest Nasdaq-100 holdings and
    the 30 Dow stocks (``pbarscan.py``), for the P-Bars view.

    Each stock's 5-minute extended-hours bars are fetched as the Chart view's
    P-Bars pane fetches them, and its p-bars found the same way and stored.
    ``items`` holds the open ones, highest chance by day 10 first; ``symbols``
    says how each stock's fetch went, so one that failed is named, not
    dropped, and the p-bars it had open when last seen are listed with
    ``stale`` set. A scan in which every stock loaded is kept for two
    minutes, one in which some failed for 20 seconds, one in which none
    loaded not at all. Returns 200 with ``{"available": false, "reason":
    ...}`` when the provider cannot serve bars and nothing is stored.
    """
    provider = get_provider()
    source = getattr(provider, "provider", provider)
    if not isinstance(source, PriceHistoryProvider):
        return {"available": False, "reason": f"the {provider.name} provider does not supply price history"}
    store = provider.store

    async with _scan_lock:
        cached = _scan_cache.get("all")
        now = time.monotonic()
        if cached and now - cached[0] < min(cached[2], _SCAN_MIN_SECONDS if refresh else _SCAN_TTL_SECONDS):
            return {**cached[1], "age_seconds": round(now - cached[0], 1)}

        plan, _ = technicals.plan_for("5D", "5m", session="eth")
        shift = technicals.SESSIONS["eth"]["date_shift"]
        sem = asyncio.Semaphore(_SCAN_CONCURRENCY)
        todo = pbarscan.symbols()
        # The first alone, so a lapsed access token is refreshed once rather
        # than by every fetch at the same time. If that fails on the login,
        # every other fetch would too: they are not made.
        first = await _scan_one(todo[0], source, plan, shift, sem, store)
        if first.pop("auth", False):
            rest = await asyncio.gather(*(
                _scan_failed({"symbol": s, "name": pbarscan.names().get(s, s), "groups": pbarscan.groups_of(s)},
                             first["reason"], store) for s in todo[1:]))
        else:
            rest = await asyncio.gather(*(_scan_one(s, source, plan, shift, sem, store) for s in todo[1:]))
        scanned = [first, *rest]
        for s in scanned:
            s.pop("auth", None)

        items = [r for s in scanned for r in s.pop("items")]
        items.sort(key=lambda r: (r["chance"] is None, -(r["chance"] or 0), abs(r["left_pct"])))
        good = [s for s in scanned if s["ok"]]
        stale = [s for s in scanned if not s["ok"] and s.get("stale_as_of")]
        notes = []
        if not good:
            notes.append("No stock's 5-minute history loaded, so there is nothing new to scan.")
        elif len(good) < len(scanned):
            notes.append(f"{len(scanned) - len(good)} of {len(scanned)} stocks did not load; "
                         "they are listed with the reason.")
        if stale:
            notes.append(f"{len(stale)} of them had open p-bars when last scanned; those are listed as they "
                         "were then, marked with the time, and their prices and chances are not current.")
        payload = {
            "available": bool(good or items),
            "reason": None if good else (scanned[0].get("reason") or "no stock loaded"),
            "provider": provider.name,
            "synthetic": any(s.get("synthetic") for s in good),
            "scanned_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "lists_as_of": pbarscan.LISTS_AS_OF,
            "groups": {k: {"label": g["label"], "source": g["source"], "symbols": [s for s, _ in g["members"]]}
                       for k, g in pbarscan.GROUPS.items()},
            "symbols": scanned,
            "items": items,
            "rules": [*pbars.RULES, pbarscan.RULE],
            "notes": notes,
            "params": asdict(pbars.PBarParams()),
        }
        if good:
            ttl = _SCAN_TTL_SECONDS if len(good) == len(scanned) else _SCAN_MIN_SECONDS
            _scan_cache["all"] = (time.monotonic(), payload, ttl)
        return {**payload, "age_seconds": 0.0}


#: What ``status`` may be on /api/pbars/history.
_PBAR_STATUSES = ("open", "closed", "expired", "withdrawn")


@app.get("/api/pbars/history")
async def api_pbars_history(
    symbol: str | None = Query(None, description="one symbol, or every stored one"),
    status: str | None = Query(None, description=" ".join(_PBAR_STATUSES)),
    limit: int = Query(200, ge=1, le=5000),
):
    """Stored p-bars, newest first: every one a scan or chart has found, with
    the status it had when last seen (open, closed, expired, or withdrawn:
    no longer found on the latest bars) and when it was first and last seen."""
    if status is not None and status not in _PBAR_STATUSES:
        raise HTTPException(400, f"status must be one of {list(_PBAR_STATUSES)}")
    key = _resolve(symbol).key if symbol else None
    store = get_provider().store
    items = await asyncio.to_thread(store.pbar_history, key, status=status, limit=limit)
    return {"symbol": key, "status": status, "count": len(items), "items": items}


# ---------------------------------------------------------------------
# Playbook (playbook.py)
# ---------------------------------------------------------------------

#: Symbol -> (when built, payload). Two views and several tabs share one card.
_PLAY_TTL_SECONDS = 30.0
_play_cache: dict[str, tuple[float, dict]] = {}
#: Symbol -> (trading day, source key, its chain, the saved ones), kept once
#: the day's plan is fixed, so a chain refetched at midday cannot move it.
_play_chains: dict[str, tuple] = {}
_play_lock = asyncio.Lock()


async def _play_bars(inst, source, range_key: str, interval: str, session: str | None = None, adjust: bool = True):
    """Bars on the symbol's longest session, shared with the charts through
    ``_tech_bars`` and, with ``adjust``, adjusted for contract changes.
    Returns (bars, the session's date shift)."""
    session = session or ("futures" if inst.is_future else "rth" if inst.quote_symbol.startswith("$") else "eth")
    plan, _ = technicals.plan_for(range_key, interval, session=session)
    bars, _ = await _tech_bars(inst, source, plan)
    if adjust and inst.quarterly_rolls:
        bars, _ = await asyncio.to_thread(futures.back_adjust, bars)
    return bars, technicals.SESSIONS[session]["date_shift"]


def _saved_chains(provider: CachedProvider, inst):
    """``day -> the chain stored on that trading day``, or None, read from the
    database once: a past day's chain does not change."""
    found: dict[date, object] = {}

    def on(day: date):
        if day not in found:
            found[day] = autosave.saved_chain(provider.store, inst.key, day)
        return found[day]
    return on


async def _play_build(inst) -> dict:
    """The card, read from the first of the symbol's option sources whose
    chain is current. An old chain would state yesterday's greeks as today's."""
    provider = get_provider()
    source = getattr(provider, "provider", provider)
    if not isinstance(source, PriceHistoryProvider):
        return {"available": False, "reason": f"the {provider.name} provider does not supply price history"}
    try:
        five, shift = await _play_bars(inst, source, "5D", "5m")
        daily, _ = await _play_bars(inst, source, "1Y", "1D")
        swings, _ = await _play_bars(inst, source, "1Y", "1D", adjust=False)
    except _NoBars as exc:
        return {"available": False, "reason": f"price history did not load: {exc}"}
    vix_bars = None
    if playbook.uses_vix(inst.key):
        try:
            vix_bars, _ = await _play_bars(_resolve("$VIX"), source, "5D", "5m", session="eth")
        except _NoBars:
            pass                        # the vanna check says it was not judged

    day = playbook.session_day(five, shift)
    held, why = _play_chains.get(inst.key), []
    for key in ([held[1]] if held and held[0] == day else playbook.sources(inst.key)):
        src = _resolve(key)
        if held and held[0] == day:
            chain, history = held[2:]
        else:
            if src.exposure_unavailable:
                why.append(f"{key}: {src.exposure_unavailable}")
                continue
            try:
                async with _lock:
                    chain = await asyncio.to_thread(provider.get_chain, src, max_dte=60)
            except Exception as exc:    # this source is out; the next may not be
                why.append(f"{key}: {str(exc)[:160]}")
                continue
            if chain.meta.get("stale") or chain.meta.get("oi_unavailable"):
                why.append(f"{key}: {chain.meta.get('degraded_reason') or 'the chain is out of date'}")
                continue
            history = _saved_chains(provider, src)
        try:
            src_five = None if src.key == inst.key else (await _play_bars(src, source, "5D", "5m"))[0]
            card = await asyncio.to_thread(
                playbook.build, inst.key, five=five, daily=daily, swings=swings, shift_hours=shift, chain=chain, source=src.key,
                source_five=src_five, history=history, vix=vix_bars)
        except (_NoBars, ValueError) as exc:
            why.append(f"{key}: {exc}")
            continue
        if card.get("fixed"):
            _play_chains[inst.key] = (day, src.key, chain, history)
        saved = await asyncio.to_thread(autosave.saved_at, provider.store, src.key, day)
        return {**card, "synthetic": bool(chain.meta.get("synthetic")),
                "saved": saved.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") if saved else None}
    return {"available": False, "reason": "No current option chain to read. " + "; ".join(why)}


@app.get("/api/playbook")
async def api_playbook(symbol: str = Query("ES")):
    """A GEX analyst's read, by rule: greek checks, first target, volume check, extension zone.

    Four greek checks on the next expiry (gamma with its flip, the `trigger`; delta; vanna with VIX;
    charm against the previous afternoon) give the `stance`, re-read all day. Each of `scenarios` has
    the first `target` (the biggest call or put gamma strike 0.25 to 2 daily moves away), the `volume`
    behind the move, and the extension `zone` (61.8% to 78.6% back through the year's big swing).
    Those levels are fixed at 09:20 ET and then tracked.

    ES and SPX are read from SPX options, or SPY's when SPX has no current chain; NQ and NDX from NDX
    or QQQ. The chances come from distance, time and volatility, not from the greeks.

    Returns 200 with `{"available": false, "reason": ...}` when bars or a current chain are missing;
    404 for a malformed symbol.
    """
    inst = _resolve(symbol)
    async with _play_lock:
        cached = _play_cache.get(inst.key)
        if cached and time.monotonic() - cached[0] < _PLAY_TTL_SECONDS:
            return cached[1]
        payload = {"symbol": inst.key, **await _play_build(inst)}
        _play_cache[inst.key] = (time.monotonic(), payload)
    return payload


def _aggregation_ms(iv: technicals.TechInterval) -> int:
    """The bar size as thinkScript's GetAggregationPeriod() reports it."""
    if iv.intraday:
        return iv.minutes * 60_000
    return 7 * 86_400_000 if iv.kind == "weekly" else 86_400_000


# ---------------------------------------------------------------------
# User studies: thinkScript saved for the Chart view (studies.py)
# ---------------------------------------------------------------------


def _study_error(exc: Exception) -> HTTPException:
    detail = exc.to_dict() if isinstance(exc, studies.ThinkScriptError) else {"message": str(exc)}
    return HTTPException(422, detail)


@app.get("/api/studies")
async def api_studies_list():
    """Saved studies, each with its script's inputs and plots (or its error)."""
    return {"studies": await asyncio.to_thread(studies.list_studies),
            "path": str(studies.studies_path())}


@app.post("/api/studies/validate")
async def api_studies_validate(payload: dict = Body(...)):
    """Parse a script without saving it. 200 either way, with ``ok``."""
    return await asyncio.to_thread(studies.check, str(payload.get("script", "")))


@app.post("/api/studies")
async def api_studies_create(payload: dict = Body(...)):
    """Save a study: ``{name, script, inputs?, enabled?}``. 422 with the
    line and column when the script cannot run."""
    try:
        return await asyncio.to_thread(studies.create, payload)
    except studies.ThinkScriptError as exc:
        raise _study_error(exc) from None


@app.put("/api/studies/{study_id}")
async def api_studies_update(study_id: str, payload: dict = Body(...)):
    """Change any of name, script, inputs, enabled."""
    try:
        return await asyncio.to_thread(studies.update, study_id, payload)
    except studies.StudyNotFound:
        raise HTTPException(404, f"no study {study_id!r}") from None
    except studies.ThinkScriptError as exc:
        raise _study_error(exc) from None


@app.delete("/api/studies/{study_id}")
async def api_studies_delete(study_id: str):
    try:
        await asyncio.to_thread(studies.delete, study_id)
    except studies.StudyNotFound:
        raise HTTPException(404, f"no study {study_id!r}") from None
    return {"ok": True}


# ---------------------------------------------------------------------
# VIX view
#
# The futures curve is CBOE's end-of-day files: CBOE's delayed-quotes API
# refuses scripted clients and Schwab does not quote CFE futures (vix.py has
# the detail). Schwab, when connected, adds the live index levels and
# today's candle. Neither endpoint needs the exposure provider to work: in
# mock mode both are drawn from CBOE alone, so nothing synthetic is mixed in.
# ---------------------------------------------------------------------

_cboe: vix.CboeFeed | None = None

#: Live quotes for the VIX view, {symbols: (fetched_at, quotes)}. One batched
#: call serves both charts and every open tab for this long.
_VIX_QUOTE_TTL_SECONDS = 15.0
_vix_quote_cache: dict[tuple, tuple[float, dict]] = {}


def get_cboe() -> vix.CboeFeed:
    """The CBOE file feed, built on first use (no client at import time)."""
    global _cboe
    if _cboe is None:
        _cboe = vix.CboeFeed()
    return _cboe


def set_cboe(feed: vix.CboeFeed) -> None:
    """Override the CBOE feed (tests pass one with canned files)."""
    global _cboe
    _cboe = feed
    _vix_quote_cache.clear()


def _vix_quotes() -> tuple[dict, str | None]:
    """Live quotes for every VIX-view symbol, or ({}, why there are none).

    Not an error when absent: each line falls back to CBOE's last close.
    """
    source = _breadth_source()
    if not isinstance(source, QuoteProvider):
        return {}, None
    key = vix.QUOTE_SYMBOLS
    cached = _vix_quote_cache.get(key)
    now = time.monotonic()
    if cached and now - cached[0] < _VIX_QUOTE_TTL_SECONDS:
        return cached[1], None
    try:
        quotes = source.get_quotes(list(key))
    except Exception as exc:  # optional: a timeout must not fail the curve (httpx errors are not ProviderError)
        return {}, f"Live index quotes failed ({str(exc)[:160]}); the lines are CBOE's last close."
    _vix_quote_cache[key] = (now, quotes)
    return quotes, None


@app.get("/api/vix/term-structure")
async def api_vix_term_structure():
    """The VX futures term structure: every monthly contract on the latest trade date.

    Per contract: `last` (the final trade, or the settlement price when there was none, as
    `last_source` says), `open`, `high`, `low`, `settle`, `prev_close`, `prev_settle`,
    `change`, `volume`, `open_interest`, `expiry` and `dte`. `indexes` are the VIX9D, VIX,
    VIX3M, VIX6M, VIX1Y and VIXMO levels, each with its `source` (`schwab` live, or `cboe`
    last close) and `asof`; `hv` is S&P 500 realised volatility over 10, 20 and 30 sessions.

    End of day by construction: CBOE's delayed-quotes feed refuses scripted clients and
    Schwab does not quote CFE futures, so `trade_date` is the session the curve is from.
    Returns 200 with `{"available": false, "reason": ...}` when CBOE's files cannot be read.
    """
    quotes, quote_note = await asyncio.to_thread(_vix_quotes)
    try:
        payload = await asyncio.to_thread(vix.term_structure, get_cboe(), quotes=quotes)
    except vix.CboeUnavailable as exc:
        return {"available": False, "reason": f"CBOE's VX files could not be read: {exc}"}
    if quote_note:
        payload["notes"].append(quote_note)
    payload["provider"] = get_provider().name
    payload["live_quotes"] = bool(quotes)
    return payload


@app.get("/api/vix/index")
async def api_vix_index(
    symbol: str = Query("VIX1D", description=" ".join(vix.CHART_SYMBOLS)),
    range: str = Query("3M", description=" ".join(vix.CHART_RANGES)),
):
    """Daily candles for a VIX-family index, with RSI 14 and the 200-week average.

    From CBOE's daily history file, which starts at the index's launch (VIX1D: May 2022); while
    Schwab is connected and has a newer print, today's candle is its live quote (`live`). RSI
    and the average are computed over the full history and then trimmed to `range`. 400 for an
    unknown `symbol` or `range`; 200 with `{"available": false, "reason": ...}` when the file
    cannot be read.
    """
    if symbol not in vix.CHART_SYMBOLS:
        raise HTTPException(400, f"symbol must be one of {list(vix.CHART_SYMBOLS)}")
    if range not in vix.CHART_RANGES:
        raise HTTPException(400, f"range must be one of {list(vix.CHART_RANGES)}")
    quotes, _ = await asyncio.to_thread(_vix_quotes)
    quote = quotes.get(vix.CHART_SYMBOLS[symbol][1])
    try:
        payload = await asyncio.to_thread(vix.index_chart, get_cboe(), symbol, range, quote=quote)
    except vix.CboeUnavailable as exc:
        return {"available": False, "symbol": symbol, "reason": f"CBOE's {symbol} history could not be read: {exc}"}
    payload["provider"] = get_provider().name
    return payload


# ---------------------------------------------------------------------
# Gamma History view (gamma.py)
# ---------------------------------------------------------------------


def _gamma_symbol(symbol) -> str:
    key = str(symbol or "").strip().upper()
    if key not in gamma.SYMBOLS:
        raise HTTPException(400, f"symbol must be one of {list(gamma.SYMBOLS)}")
    return key


@app.get("/api/gamma/history")
async def api_gamma_history(
    symbol: str = Query("SPX", description=" ".join(gamma.SYMBOLS)),
    source: str = Query("auto", pattern="^(auto|imported|gexdash)$",
                        description="imported: the reader's CSV; gexdash: the stored chain snapshots"),
    record: bool = Query(False, description="first fetch the chain if the stored one is over 12 hours old, "
                                            "so the current session is in the gexdash series"),
):
    """Net dealer gamma per day, in dollars, oldest first.

    `date`, `gex` and `price` are parallel arrays from one source, never a splice of two: the
    models differ too much in level. `sources` lists what each one holds. Returns 200 with
    `{"available": false, "reason": ...}` when the chosen source has no days.

    `record=true` uses the same cached chain as `/api/exposure`. It does nothing in mock mode:
    synthetic chains are never part of this series.
    """
    key = _gamma_symbol(symbol)
    provider = get_provider()
    note = None
    if record and provider.name != "mock":
        try:
            chain = await asyncio.to_thread(provider.get_chain, instruments.resolve(key), max_dte=60)
            if chain.meta.get("stale") or chain.meta.get("oi_unavailable"):
                note = f"The latest {key} chain was not recorded: {chain.meta.get('degraded_reason') or 'it is stale'}."
        except Exception as exc:  # the stored history is still worth drawing
            note = f"The latest {key} chain could not be fetched ({str(exc)[:160]})."
    payload = await asyncio.to_thread(gamma.history, provider.store, key, source)
    if note:
        payload["notes"].append(note)
    return payload


@app.post("/api/gamma/import")
async def api_gamma_import(payload: dict = Body(...)):
    """Replace a symbol's imported history: `{"symbol": "SPX", "csv": "date,gex..."}`.

    The file needs a `date` column and a `gex` column in dollars; `price` is optional. 422 with
    the reason when it cannot be read, and the previous import is kept.
    """
    key = _gamma_symbol(payload.get("symbol"))
    try:
        parsed = await asyncio.to_thread(gamma.save_import, key, str(payload.get("csv") or ""))
    except gamma.GammaImportError as exc:
        raise HTTPException(422, str(exc)) from None
    return {"symbol": key, "label": parsed["label"], "count": len(parsed["date"]),
            "first": parsed["date"][0], "last": parsed["date"][-1]}


# ---------------------------------------------------------------------
# Schwab connection
#
# The CLI login works but forces a terminal round-trip, and the
# authorization code is short-lived and single-use -- every second spent
# switching windows is a second it ages. This does the exchange from the
# browser tab that already has the redirect URL in it.
#
# Deliberately not requiring the loopback listener: that needs port 443
# (root) or a re-registered callback. This works with whatever callback the
# Schwab app already has.
# ---------------------------------------------------------------------


def _schwab_auth():
    """The live provider's auth object when possible, else a fresh one.

    Reusing the cached provider's instance means a successful exchange
    updates its in-memory token too, so the very next request is authorised
    without waiting for a re-read.
    """
    from .providers.schwab import SchwabAuth

    source = getattr(get_provider(), "provider", None)
    auth = getattr(source, "auth", None)
    return auth if auth is not None else SchwabAuth()


@app.get("/api/auth/status")
async def api_auth_status():
    """Credential and token state. Never returns secret material."""
    from .config import settings_report

    auth = _schwab_auth()
    status = auth.status()
    status["provider"] = get_provider().name
    status["authorize_url"] = auth.authorize_url() if auth.configured else None
    status["redirect_candidates"] = auth.redirect_candidates() if auth.configured else []
    status["settings"] = [
        {"key": k, "value": v, "source": src} for k, v, src in settings_report()
    ]
    return status


@app.post("/api/auth/exchange")
async def api_auth_exchange(payload: dict = Body(...)):
    """Exchange a pasted redirect URL (or bare code) for tokens."""
    from .providers.schwab import _extract_code

    auth = _schwab_auth()
    if not auth.configured:
        raise HTTPException(400, "SCHWAB_APP_KEY / SCHWAB_APP_SECRET are not set")

    code = _extract_code(str(payload.get("redirect_url", "")))
    if not code:
        raise HTTPException(400, "no authorization code found in that value")

    # Schwab's authorize endpoint tolerates a trailing-slash difference that
    # its token endpoint rejects, so try each form against the one code.
    errors = []
    for candidate in auth.redirect_candidates():
        try:
            await asyncio.to_thread(auth.exchange_code_value, code, redirect_uri=candidate)
        except ProviderError as exc:
            errors.append({"redirect_uri": candidate, "error": str(exc)[:300]})
            continue

        _breadth_cache.clear()
        _scan_cache.clear()           # a scan kept from before the login says "not logged in"
        status = auth.status()
        return {
            "ok": True,
            "redirect_uri_accepted": candidate,
            "configured_redirect_uri": auth.callback_url,
            "mismatch": candidate != auth.callback_url,
            "access_expires_in_minutes": status["access_expires_in_minutes"],
            "refresh_expires_in_days": status["refresh_expires_in_days"],
        }

    return {
        "ok": False,
        "attempts": errors,
        "hint": (
            "Credentials are not the issue if Basic auth was accepted. With expiry and "
            "both redirect_uri forms ruled out, the remaining cause is app state: the app "
            "must be 'Ready For Use' on developer.schwab.com. 'Approved - Pending' "
            "authorizes fine but cannot exchange codes."
        ),
    }


@app.post("/api/auth/logout")
async def api_auth_logout():
    """Delete the stored token. Requires a fresh browser consent afterwards."""
    auth = _schwab_auth()
    existed = auth.token_path.exists()
    if existed:
        auth.token_path.unlink()
    auth._token = None
    _breadth_cache.clear()
    _scan_cache.clear()
    return {"ok": True, "removed": existed}


@app.get("/connect")
async def connect_page():
    """Browser page for connecting a Schwab account: open the consent link, then paste the redirect URL."""
    # no-cache, as for the dashboard: a cached page beside updated styles
    # renders wrong without failing.
    return FileResponse(STATIC_DIR / "connect.html", headers={"Cache-Control": "no-cache, must-revalidate"})


@app.get("/api/breadth")
async def api_breadth(
    symbol: str = Query("SPX", description="instrument; its family selects the exchange"),
    exchange: str | None = Query(None, description="override: NYSE or NASDAQ"),
    history: int = Query(240, ge=0, le=1000),
):
    """Exchange market internals for the instrument's family.

    Served from a server-side 60s cache shared by every client. Returns 200
    with ``{"available": false, "reason": ...}`` when the provider cannot
    serve breadth -- nothing else on the dashboard depends on it.
    """
    inst = _resolve(symbol)
    if exchange is None:
        family = next((f for f, keys in instruments.FAMILIES.items() if inst.key in keys), None)
        exchange = FAMILY_EXCHANGE.get(family, "NYSE")
    exchange = exchange.upper()
    if exchange not in FAMILY_EXCHANGE.values():
        raise HTTPException(400, f"exchange must be one of {sorted(set(FAMILY_EXCHANGE.values()))}")

    source = _breadth_source()
    if not isinstance(source, BreadthProvider):
        return {"available": False, "exchange": exchange,
                "reason": f"the {get_provider().name} provider does not supply market internals"}

    cached = _breadth_cache.get(exchange)
    now = time.monotonic()
    if cached and now - cached[0] < _BREADTH_TTL_SECONDS:
        payload = dict(cached[1])
        # An explicit flag, not an inferred one: two calls inside the same
        # tenth of a second both round to 0.0s, so a duration cannot signal
        # a cache hit.
        payload["cached"] = True
        payload["cached_seconds"] = round(now - cached[0], 1)
    else:
        try:
            snap = await asyncio.to_thread(source.get_breadth, exchange)
        except BreadthUnavailable as exc:
            return {"available": False, "exchange": exchange, "reason": str(exc)}
        except ProviderError as exc:
            return {"available": False, "exchange": exchange, "reason": f"provider error: {exc}"}

        payload = snap.to_dict()
        payload["available"] = True
        payload["cached"] = False
        payload["cached_seconds"] = 0.0
        payload["symbols"] = symbols_for_family(
            next((f for f, keys in instruments.FAMILIES.items() if inst.key in keys), "S&P 500")
        )[1]
        _breadth_cache[exchange] = (now, payload)

        # Accumulate the session A/D line: point-in-time quotes give the
        # counts, the line has to be built as the session runs.
        try:
            get_provider().store.save_breadth(exchange, snap.advancing, snap.declining, snap.net)
        except Exception:  # a sample failing to persist must not fail the read
            pass

    if history:
        try:
            payload["history"] = get_provider().store.breadth_history(exchange, limit=history)
        except Exception:
            payload["history"] = []
    return payload


@app.get("/api/symbol")
async def api_symbol(symbol: str = Query(..., description="anything a user may type: AAPL, BRK.B, $RUT, /CL, SPX")):
    """What a typed symbol resolves to, before anything is fetched for it.

    A registered symbol or alias (``/ES``, ``$SPX``) returns its verified spec; any other
    well-formed symbol returns the generic specs it would be priced with (``generic: true``).
    ``exposure`` says whether the Terminal and Columns views can compute exposure for it, and
    why not. Whether the provider has the symbol is answered by the data endpoints. 404 for a
    malformed symbol, with what a symbol may look like.
    """
    inst = _resolve(symbol)
    return {
        "symbol": inst.key,
        "label": inst.label,
        "registered": not inst.generic,
        "generic": inst.generic,
        "model": inst.model,
        "multiplier": None if inst.exposure_unavailable else inst.multiplier,
        "exercise_style": inst.exercise_style,
        "future": inst.is_future,
        "quarterly_rolls": inst.quarterly_rolls,
        "exposure": {"available": inst.exposure_unavailable is None,
                     "reason": inst.exposure_unavailable},
    }


@app.get("/api/health")
async def api_health():
    """Whether the server and its store answer: ``database`` names the store
    (postgres or sqlite) and, for Postgres, what it holds. 503 when the store
    does not answer, so a container health check can use it."""
    info = await asyncio.to_thread(get_provider().store.health)
    body = {"ok": bool(info.get("ok")), "provider": get_provider().name, "database": info}
    if not body["ok"]:
        from fastapi.responses import JSONResponse
        return JSONResponse(body, status_code=503)
    return body


@app.get("/api/meta")
async def api_meta():
    """What the dashboard needs to build its controls: instruments, families and valid parameter values.

    Also the current session phase, the provider name, the bar-size/range matrices for the two chart
    endpoints (`chart` for `/api/history`, `technicals` for `/api/technicals`) and the exchange each
    instrument family takes its breadth from.
    """
    return {
        "instruments": [
            {
                "key": i.key,
                "label": i.label,
                "multiplier": i.multiplier,
                "model": i.model,
                "exercise_style": i.exercise_style,
                "note": i.note,
            }
            for i in instruments.REGISTRY.values()
        ],
        "families": instruments.FAMILIES,
        "session": market_phase(),
        "expiry_windows": sorted(EXPIRY_WINDOWS),
        "dealer_signs": ["long_calls_short_puts", "short_calls_long_puts", "all_long"],
        "flip_methods": ["spot_solve", "cumulative"],
        "provider": get_provider().name,
        "views": ["columns", "terminal", "chart", "vix", "gamma"],
        "chart": capability_matrix(),
        "technicals": technicals.capabilities(),
        "exchanges": FAMILY_EXCHANGE,
    }


@app.get("/")
async def index():
    """The dashboard. `?symbol=`, `?view=` and `?theme=` are read by the page itself."""
    return FileResponse(
        STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache, must-revalidate"}
    )


class _RevalidatingStatic(StaticFiles):
    """Serve the dashboard assets with ``no-cache``.

    Not a performance concession — a correctness one. The markup, CSS and JS
    here change as a unit, and a browser holding one stale file renders the
    other two wrong *without failing*: unstyled SVG falls back to black fill
    and no stroke, so a missing rule looks exactly like a drawing bug and
    gets debugged as one. ``no-cache`` still allows a conditional request, so
    the cost is a 304 on a localhost single-user app.
    """

    def file_response(self, *args, **kwargs):
        """The base response, with ``Cache-Control: no-cache, must-revalidate``."""
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response


if STATIC_DIR.exists():
    app.mount("/static", _RevalidatingStatic(directory=STATIC_DIR), name="static")


def main() -> None:
    """The ``gexdash`` command: serve the app with uvicorn on ``GEXDASH_HOST``:``GEXDASH_PORT``,
    127.0.0.1:8420 by default."""
    import uvicorn

    uvicorn.run(
        app,
        host=os.environ.get("GEXDASH_HOST", "127.0.0.1"),
        port=int(os.environ.get("GEXDASH_PORT", "8420")),
        log_level="info",
    )


if __name__ == "__main__":
    main()
