"""The Playbook card: one GEX analyst's read, built by rule.

The read being automated comes from that analyst's notes and the screens they
were written from (2026-12-17 and 12-18). In rules:

1. **Greeks**, on the options that expire next (the same day, for an index),
   101 strikes around price, re-read all day.

   * Gamma is bullish when net GEX is positive and price is above the gamma
     flip, the analyst's "full bullish trigger".
   * Delta is bullish when calls outweigh puts.
   * Vanna is bullish when it is positive and VIX is falling.
   * Charm is nearly always negative. Less than half of the previous
     afternoon's is bullish; otherwise it marks a rally as a trap.

   The first three give the side. With charm it is "fully bullish"; with
   charm still negative it is a trap rally.
2. **First target.** The strike with the most call gamma above price (put
   gamma below it), 0.25 to 2 normal daily moves away.
3. **Volume.** Whether price got there on strong volume for the time of day,
   mostly in candles going its way.
4. **Extension zone.** The 61.8% to 78.6% retracement, on a log scale, of the
   fall from the year's high to the low since. A top there is a lower high.

The levels are fixed at 09:20 ET, ten minutes before the open, and followed
from there: a target recomputed on each tick would retreat as price approached
it. The bearish side mirrors the bullish one; the analyst's notes cover only
the latter.

What is and is not evidence
---------------------------
The chances come from distance, time and volatility (``pbars.py``), not from
the greeks: gexdash has no stored history of the greeks to test them on. The
volume check was tested (see :data:`VOLUME_NOTE`) and adds little.

The charm rule follows the analyst against the arithmetic. Under the dealer
convention used here negative charm means dealer delta decays, and dealers
*buy* to stay hedged; the analyst reads it as selling pressure. It also sets
one day's expiry against the next one's, which differ in size anyway. The check
says so next to the number.

Futures options are not served by Schwab, so ES and NQ are read from index or
ETF options, with strikes converted by the ratio of the two prices.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, fields, replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Callable

import numpy as np

from . import exposure
from .chain import OptionChain
from .exposure import ExposureConfig
from .pbars import BAR_MINUTES, PBarParams, _Travel, _trading_days, daily_vol, touch_chance
from .sessions import EXCHANGE_TZ

__all__ = ["PlayParams", "VOLUME_NOTE", "build", "sources", "session_day", "uses_vix"]

#: Whose options to read, best first. A symbol not listed uses its own.
_SOURCES = {
    "ES": ("SPX", "SPY"), "SPX": ("SPX", "SPY"), "SPY": ("SPY",),
    "NQ": ("NDX", "QQQ"), "NDX": ("NDX", "QQQ"), "QQQ": ("QQQ",),
}

#: 32 symbols, 2026-04 to 2026-12: 1,021 times price first moved 0.75 normal
#: daily moves from the prior close in regular hours, 218 on strong volume.
VOLUME_NOTE = (
    "In 1,021 past cases, strong volume at a first target went with another half-day's move "
    "the same day 39% of the time, against 32% without it, and made no difference over the next 10 days."
)


@dataclass(frozen=True)
class PlayParams:
    """Every threshold, echoed in the payload."""

    anchor_minute: int = 9 * 60 + 20    # ET; the plan is fixed here
    expiry_window: str = "30dte"        # options that pick the first target
    strikes: int = 50                   # strikes each side of price in the greek totals
    charm_shrink: float = 0.5           # negative charm has to lose this much to stop counting against
    reference_minute: int = 15 * 60 + 20    # ET; the previous day's reading it is compared with
    vix_move: float = 1.0               # % change in VIX that counts
    target_min: float = 0.25            # nearest and farthest target, in daily moves
    target_max: float = 2.0
    swing_days: int = 250               # the year the big swing is looked for in
    swing_min: float = 4.0              # smallest swing worth retracing, in daily moves
    zone_near: float = 0.618            # the zone's edges, as shares of that swing
    zone_far: float = 0.786
    pace_strong: float = 1.2            # volume / usual for the time of day
    share_strong: float = 0.55          # share of it in candles going price's way
    pace_sessions: int = 20


def sources(key: str) -> tuple[str, ...]:
    """The instruments whose options describe ``key``, best first."""
    return _SOURCES.get(key, (key,))


def uses_vix(key: str) -> bool:
    """Whether VIX is this symbol's volatility: the index families only."""
    return key in _SOURCES


def _money(v: float) -> str:
    a, sign = abs(v), "−" if v < 0 else "+"
    for size, unit in ((1e12, "T"), (1e9, "B"), (1e6, "M")):
        if a >= size:
            return f"{sign}${a / size:.1f}{unit}"
    return f"{sign}${a:,.0f}"


def _px(v: float) -> str:
    return f"{v:,.0f}" if v >= 1000 else f"{v:,.2f}"


def _local(times) -> list[datetime]:
    epoch = np.asarray(times).astype("datetime64[s]").astype("int64")
    return [datetime.fromtimestamp(int(t), tz=EXCHANGE_TZ) for t in epoch]


def session_day(bars, shift_hours: float) -> date | None:
    """The trading day of the newest bar, which the plan belongs to."""
    return _trading_days(bars.time[-1:], shift_hours)[0] if len(bars.close) else None


# ---------------------------------------------------------------- the greeks


def _greeks(chain: OptionChain, spot: float, when: datetime, p: PlayParams) -> dict | None:
    """The totals and the flip for the next expiry after ``when``, over the
    ``p.strikes`` strikes each side of ``spot``, with the chain re-priced at
    that price and time. ``delta`` nets calls against puts: taking dealers to
    be long every call and short every put would make it positive always.
    None when no contract is left or none is held."""
    later = chain.expiry > np.datetime64(when.astimezone(timezone.utc).replace(tzinfo=None), "s")
    if not later.any():
        return None
    front = chain.expiry[later].min()
    keep = chain.expiry == front
    strikes = np.unique(chain.strike[keep])
    keep &= np.isin(chain.strike, strikes[np.argsort(np.abs(strikes - spot), kind="stable")[:2 * p.strikes + 1]])
    if not np.nansum(chain.open_interest[keep]) > 0:
        return None
    rows = {f.name: getattr(chain, f.name)[keep] for f in fields(chain)
            if isinstance(getattr(chain, f.name), np.ndarray) and len(getattr(chain, f.name)) == len(keep)}
    book = replace(chain, **rows, spot=float(spot), asof=when)
    cfg = ExposureConfig(expiry_window="all")
    res = exposure.compute(book, cfg)
    net = exposure.compute(book, replace(cfg, dealer_sign="all_long", flip_method="cumulative"))
    return {"gex": res.totals["gex"], "delta": net.totals["dex"], "vanna": res.totals["vanx"], "charm": res.totals["cex"],
            "flip": res.levels["gamma_flip"].strike, "expiry": str(front)[:10]}


def _checks(now: dict, ref: dict | None, spot: float, vix: dict | None, scale: float, p: PlayParams) -> list[dict]:
    """The four checks. ``state`` is +1 bullish, -1 bearish, 0 neither;
    ``ref`` is the previous afternoon's reading, if there is one."""
    out = []

    def add(key, label, state, text, note=None):
        out.append({"key": key, "label": label, "state": state, "value": now[key], "was": ref[key] if ref else None,
                    "show": _money(now[key]), "text": text, "note": note})

    gex, flip = now["gex"], now["flip"]
    above = None if flip is None else spot >= flip
    state = 1 if gex > 0 and above is not False else -1 if gex < 0 and not above else 0
    text = f"Net gamma is {'positive' if gex > 0 else 'negative'}"
    if flip is not None:
        text += (f" and price is {'above' if above else 'below'} the flip at {_px(flip * scale)}" if state else
                 f", but price is still {'above' if above else 'below'} the flip at {_px(flip * scale)}: "
                 f"crossing it is the {'bullish' if gex > 0 else 'bearish'} trigger")
    if ref and ref["gex"] * gex < 0:
        text += ". It has changed sign since the previous afternoon"
    add("gex", "Gamma", state, text + ".",
        "Positive gamma damps moves in both directions. It steadies a rise more than it causes one." if state > 0 else None)

    d = now["delta"]
    add("delta", "Delta", (d > 0) - (d < 0),
        f"{'Calls outweigh puts' if d > 0 else 'Puts outweigh calls' if d < 0 else 'Calls and puts balance'}.",
        "It mostly follows price: a rally puts calls in the money." if d else None)

    v = now["vanna"]
    sign = "positive" if v > 0 else "negative"
    if vix is None:
        add("vanna", "Vanna", 0, f"Vanna is {sign}, but not judged: this needs VIX, which is not available here.")
    else:
        move = vix["change_pct"]
        state = 0 if abs(move) < p.vix_move or v == 0 else (1 if (v > 0) == (move < 0) else -1)
        flow = "which has dealers buying" if state > 0 else "which has dealers selling" if state < 0 else "too little to matter"
        add("vanna", "Vanna", state, f"Vanna is {sign} and VIX is {'up' if move > 0 else 'down'} "
                                     f"{abs(move):.1f}% from the same time the previous day, {flow}.")

    c = now["charm"]
    if c >= 0:
        state, text = 1, "There is no negative charm."
    elif not ref:
        state, text = 0, "Charm is negative. Without the previous afternoon's reading, whether it has shrunk is unknown."
    elif ref["charm"] >= 0:
        state, text = -1, "Charm has turned negative since the previous afternoon."
    else:
        change = c / ref["charm"] - 1
        state = 1 if change <= -p.charm_shrink else -1
        size = f"{abs(change):.0%} {'smaller' if change < 0 else 'larger'} than" if abs(change) >= 0.005 else "the same as"
        text = f"Negative charm is {size} the previous afternoon's{'' if state > 0 else ', so it still counts against a rally'}."
    add("charm", "Charm", state, text,
        "The analyst's rule. The hedging arithmetic says the reverse for this dealer convention: negative charm has "
        "dealers buying as time passes. Each day's reading is also a different expiry, and their sizes differ.")
    return out


def _stance(checks: list[dict]) -> dict:
    """The verdict. Gamma, delta and vanna give the side, two more one way
    than the other; charm only says how far to trust it. ``trap`` is the
    analyst's trap rally: all three bullish, charm still against them."""
    state = {c["key"]: c["state"] for c in checks}
    bull, bear = (sum(s == side for s in state.values()) for side in (1, -1))
    net = state["gex"] + state["delta"] + state["vanna"]
    side = 1 if net >= 2 else -1 if net <= -2 else 0
    name = {1: "bullish", -1: "bearish"}.get(side)
    trap = net == 3 and state["charm"] < 0
    label = ("Mixed" if not side else f"Leaning {name}" if abs(net) < 3 else f"Fully {name}" if state["charm"] == side
             else "Bullish, trap risk" if trap else name.capitalize())
    return {"side": side, "bull": bull, "bear": bear, "of": len(checks), "trap": trap, "label": label}


# -------------------------------------------------------- volume and the zone


def _volume(five, local, dn, j: int, side: int, p: PlayParams) -> dict | None:
    """Regular-hours volume up to bar ``j`` against the median of the sessions
    before it at the same time of day, and the share in candles going
    ``side``'s way. None before the open or where the feed has no volume."""
    minute = np.array([t.hour * 60 + t.minute for t in local])
    regular = (minute >= 570) & (minute < 960)
    v = np.nan_to_num(np.asarray(five.volume, dtype=float))
    today = np.flatnonzero(regular & (dn == dn[j]) & (np.arange(len(dn)) <= j))
    if not len(today) or v[today].sum() <= 0:
        return None
    upto = minute[today[-1]]
    past = [float(v[regular & (dn == d) & (minute <= upto)].sum()) for d in range(max(0, dn[j] - p.pace_sessions), dn[j])]
    past = [x for x in past if x > 0]
    if len(past) < 5:
        return None
    body = side * (np.asarray(five.close) - np.asarray(five.open))[today]
    moved = v[today][body != 0].sum()
    pace, share = float(v[today].sum() / np.median(past)), float(v[today][body > 0].sum() / moved) if moved else 0.0
    return {"pace": round(pace, 2), "share": round(share, 3),
            "strong": bool(pace >= p.pace_strong and share >= p.share_strong)}


def _zone(daily, side: int, p: PlayParams) -> dict | None:
    """The retracement zone of the year's big swing: from its high down to
    the low since, climbed back (``side`` -1: from its low up to the high
    since, given back). Log scale, as on the analyst's chart."""
    ends, turns = (daily.high, daily.low) if side > 0 else (daily.low, daily.high)
    ends, turns = (side * np.asarray(x, dtype=float)[-p.swing_days:] for x in (ends, turns))
    if not len(ends):
        return None
    days = daily.time[-p.swing_days:]
    i = int(np.argmax(ends))
    j = i + int(np.argmin(turns[i:]))
    start, turn = float(side * ends[i]), float(side * turns[j])
    near, far = (turn * (start / turn) ** share for share in (p.zone_near, p.zone_far))
    return {"near": round(near, 2), "far": round(far, 2), "start": start, "start_day": str(days[i])[:10],
            "turn": turn, "turn_day": str(days[j])[:10]}


def _scenario(side: int, *, res, five, swings, local, dn, start: int, last: int, scale: float, price: float, vol: float,
              vol_now: float, travel, sigma, sigma_now, left: float, p: PlayParams) -> dict:
    """One direction: its first target, volume check and extension zone.
    ``res`` is the exposure by strike that picks the target."""
    step = vol * price
    high, low = np.asarray(five.high, dtype=float), np.asarray(five.low, dtype=float)
    reach = high if side > 0 else low
    live = float(five.close[last])
    word = "call" if side > 0 else "put"
    out: dict = {"side": side, "target": None, "zone": None, "volume": None, "state": "waiting"}

    gamma = np.abs(res.call_gex if side > 0 else res.put_gex)
    away = side * (res.strikes * scale - price) / step
    ok = np.flatnonzero((away >= p.target_min) & (away <= p.target_max) & (gamma > 0))
    edge = price
    hit = None
    if len(ok):
        i = int(ok[np.argmax(gamma[ok])])
        tip = float(res.strikes[i] * scale)
        edge = tip
        hits = np.flatnonzero(side * (reach[start:last + 1] - tip) >= 0)
        hit = start + int(hits[0]) if len(hits) else None
        out["target"] = {
            "price": round(tip, 2), "strike": float(res.strikes[i]), "daily_moves": round(float(away[i]), 2),
            "why": f"the most {word} gamma within two normal daily moves",
            "chance_4h_start": travel.chance(tip, price, sigma),
            "chance_4h": None if hit is not None else travel.chance(tip, live, sigma_now),
            "hit_time": str(five.time[hit]) if hit is not None else None,
        }
    out["volume"] = _volume(five, local, dn, hit if hit is not None else last, side, p)
    if out["volume"]:
        out["volume"]["at_hit"] = hit is not None

    # No zone when the swing is small, or when the target is already past it.
    z = _zone(swings, side, p)
    if z and abs(z["start"] - z["turn"]) >= p.swing_min * step and side * (z["far"] - edge) > 0:
        reached = np.flatnonzero(side * (reach[start:last + 1] - z["near"]) >= 0)
        when = (str(five.time[start + int(reached[0])]) if len(reached)
                else str(five.time[max(start - 1, 0)]) if side * (price - z["near"]) >= 0 else None)
        out["zone"] = {**z, "reached_time": when,
                       "chance_10d": None if when else round(touch_chance(z["near"], live, vol_now, max(left, 1.0)), 1)}
    if out["zone"] and out["zone"]["reached_time"]:
        out["state"] = "zone"
    elif hit is not None:
        out["state"] = "hit"
    return out


def _read(stance: dict, checks: list[dict], trigger: dict | None, s: dict | None) -> list[str]:
    """The card's sentences, in the order the analyst gives them."""
    side, word = stance["side"], "bullish" if stance["side"] >= 0 else "bearish"
    state = {c["key"]: c["state"] for c in checks}
    count = stance["bull"] if side >= 0 else stance["bear"]
    if stance["trap"]:
        lines = ["Gamma, delta and vanna are bullish but charm is still negative: the analyst's trap rally, "
                 "which can run to its targets and then fail."]
    elif not side:
        lines = [f"Mixed: {stance['bull']} of {stance['of']} greek checks are bullish and {stance['bear']} bearish, "
                 "so there is no one-way setup. Levels both ways are below."]
    else:
        lines = [f"{stance['label']}: {count} of {stance['of']} greek checks are {word}."]
    if trigger and state["gex"] == 0:
        lines.append(f"The full {'bullish' if trigger['side'] > 0 else 'bearish'} trigger is a move "
                     f"{'above' if trigger['side'] > 0 else 'below'} {_px(trigger['price'])}, the gamma flip.")
    if not side or not s:
        return lines
    t, z = s["target"], s["zone"]
    if t:
        lines.append(f"The first target, {_px(t['price'])}, has been reached." if t["hit_time"]
                     else f"The first target is {_px(t['price'])}.")
    if z:
        kind, who, end = ("lower high", "late buyers", "high") if side > 0 else ("higher low", "late sellers", "low")
        lines.append(f"{'Past it' if t else 'From here'}, on strong {'buying' if side > 0 else 'selling'} volume, the next zone is "
                     f"{_px(min(z['near'], z['far']))}–{_px(max(z['near'], z['far']))}. That is short of the year's {end} of "
                     f"{_px(z['start'])}, so a turn there would be a {kind}, trapping {who}.")
    return lines


# ---------------------------------------------------------------- the card


def build(symbol: str, *, five, daily, shift_hours: float, chain: OptionChain, source: str,
          swings=None, source_five=None, history: Callable[[date], OptionChain | None] | None = None, vix=None,
          params: PlayParams | None = None) -> dict:
    """The card for ``symbol``, as of the newest bar in ``five``.

    ``five`` are 5-minute bars and ``daily`` daily ones, both of ``symbol``
    and adjusted for contract changes. ``swings`` are the daily bars the zone
    is measured on, as each contract traded (default ``daily``).
    ``chain`` is ``source``'s; ``source_five`` its 5-minute bars, which give
    the ratio that turns its strikes into ``symbol`` prices (omit when they are
    the same instrument). ``history(day)`` returns the chain stored on
    trading day ``day``, or None. ``vix`` are 5-minute VIX bars.
    """
    p, bp = params or PlayParams(), PBarParams()
    close = np.asarray(five.close, dtype=float)
    n = len(close)
    if n < 200:
        return {"available": False, "reason": f"only {n} five-minute bars of {symbol}"}
    days = _trading_days(five.time, shift_hours)
    order = {d: k for k, d in enumerate(sorted(set(days)))}
    dn = np.array([order[d] for d in days], dtype=int)
    local = _local(five.time)
    day, last = days[-1], n - 1
    if dn[-1] < 1:
        return {"available": False, "reason": f"only one session of {symbol} bars"}

    # The bar the plan is fixed at: the last to close by 09:20 ET. A symbol
    # with no pre-market starts from its opening price instead.
    cut = datetime.combine(day, time(p.anchor_minute // 60, p.anchor_minute % 60), tzinfo=EXCHANGE_TZ)
    first = int(np.searchsorted(dn, dn[-1]))
    before = [k for k in range(first, n) if local[k] + timedelta(minutes=BAR_MINUTES) <= cut]
    if before:
        anchor, price, start = before[-1], float(close[before[-1]]), before[-1] + 1
        when = local[anchor] + timedelta(minutes=BAR_MINUTES)
    else:
        anchor, price, start = first, float(five.open[first]), first
        when = local[anchor]
    fixed = start <= last

    # Strikes to symbol prices, at the newest bar both traded by then. An older
    # ratio is wrong on the morning an ETF goes ex-dividend.
    scale = 1.0
    if source_five is not None:
        mine = np.searchsorted(five.time[:anchor + 1], source_five.time, side="right") - 1
        apart = source_five.time - five.time[np.maximum(mine, 0)]
        shared = np.flatnonzero((mine >= 0) & (source_five.time <= five.time[anchor])
                                & (apart < np.timedelta64(BAR_MINUTES, "m")))
        if not len(shared):
            return {"available": False, "reason": f"{symbol} and {source} have no five-minute bar in common"}
        scale = float(close[mine[shared[-1]]]) / float(source_five.close[shared[-1]])

    per_day = n / len(order)
    vol, vol_now = daily_vol(close[:anchor + 1], per_day, bp), daily_vol(close, per_day, bp)
    if vol <= 0:
        return {"available": False, "reason": f"not enough {symbol} history for its volatility"}

    # The greeks are read at the newest bar, and against the previous
    # afternoon when a chain was stored that day before its options expired.
    live = float(close[last])
    now = local[last] + timedelta(minutes=BAR_MINUTES)
    greeks = _greeks(chain, live / scale, now, p)
    if greeks is None:
        return {"available": False, "reason": f"no open {source} options are left to read"}
    prev = sorted(order)[-2]
    ref_at = datetime.combine(prev, time(p.reference_minute // 60, p.reference_minute % 60), tzinfo=EXCHANGE_TZ)
    old, ref = history(prev) if history else None, None
    if old is not None:
        fetched = old.asof.astimezone(EXCHANGE_TZ)
        ref_bar = max((k for k in range(first) if local[k] + timedelta(minutes=BAR_MINUTES) <= ref_at), default=None)
        if fetched.date() == prev and fetched.hour < 16 and ref_bar is not None:
            ref = _greeks(old, float(close[ref_bar]) / scale, ref_at, p)

    vix_now = None
    back = now - timedelta(days=(day - prev).days)
    if vix is not None and len(vix.close):
        vl = _local(vix.time)
        upto = [k for k, t in enumerate(vl) if t <= now]
        earlier = [k for k in upto if vl[k] <= back]
        if upto and earlier and vl[upto[-1]].date() == day:
            a, b = float(vix.close[upto[-1]]), float(vix.close[earlier[-1]])
            vix_now = {"value": a, "previous": b, "change_pct": round((a / b - 1) * 100, 2)}

    checks = _checks(greeks, ref, live / scale, vix_now, scale, p)
    stance = _stance(checks)
    trigger = None
    if greeks["flip"] is not None and greeks["gex"]:
        edge = greeks["flip"] * scale
        trigger = {"price": round(edge, 2), "side": 1 if greeks["gex"] > 0 else -1, "above": live >= edge}

    travel = _Travel(five.time, close, dn, bp)
    sigma, sigma_now = travel.sigma(anchor), travel.sigma(last)
    left = bp.active_sessions - (last - anchor) / per_day
    # Finished days only: the plan is made before this one trades.
    def finished(b):
        keep = np.array([str(t)[:10] < day.isoformat() for t in b.time], dtype=bool)
        return replace(b, **{k: getattr(b, k)[keep] for k in ("time", "open", "high", "low", "close", "volume")})

    swings = daily if swings is None else swings
    utc = when.astimezone(timezone.utc)
    res = exposure.compute(replace(chain, spot=price / scale, asof=utc), ExposureConfig(expiry_window=p.expiry_window))
    both_ways = {s: _scenario(s, res=res, five=five, swings=finished(swings), local=local, dn=dn, start=start, last=last,
                              scale=scale, price=price, vol=vol, vol_now=vol_now, travel=travel, sigma=sigma, sigma_now=sigma_now,
                              left=left, p=p) for s in (1, -1)}
    side = stance["side"]

    notes = []
    if scale != 1.0:
        notes.append(f"Read from {source} options; strikes are converted to {symbol} prices at ×{scale:.4f}.")
    if ref is None:
        notes.append("No option chain was saved before the close on the previous trading day, so charm has nothing to be "
                     "compared with. While it runs, gexdash saves SPX, SPY, NDX and QQQ each trading day; for another symbol, "
                     "open its card before the close.")
    z, other = (finished(swings), finished(daily)) if swings is not daily else (None, None)
    a, b = (_zone(x, stance["side"] or 1, p) if x is not None else None for x in (z, other))
    if a and b and abs(a["near"] / b["near"] - 1) > 0.001:
        lo, hi = sorted((b["near"], b["far"]))
        notes.append("The extension zone is measured on each contract's own prices. On a chart adjusted for contract rolls, "
                     f"such as thinkorswim's, the same zone is {_px(lo)}–{_px(hi)}.")
    if chain.asof.astimezone(EXCHANGE_TZ).date() > day:
        notes.append("The option chain is newer than this session, so contracts that expired that day are missing from it.")
    notes += [
        "The chances come from distance, time of day and volatility. The greeks do not change them: there is no stored "
        "history of the greeks to test that on.",
        *(["For a cash index, which trades only in regular hours, the 4-hour chance runs a few points high."]
          if not shift_hours else []),
        VOLUME_NOTE,
        "Open interest is published once a day, and which side dealers hold is an assumption. Other dashboards scale charm "
        "differently, so compare its change with theirs, not its size.",
    ]
    return {
        "available": True, "symbol": symbol, "source": source, "scale": round(scale, 5), "day": day.isoformat(),
        "fixed": fixed, "time": utc.replace(tzinfo=None).isoformat(), "price": price, "last": live,
        "last_time": str(five.time[last]), "daily_move": round(vol * price, 2), "chain_time": chain.asof.isoformat(),
        "expiry": greeks["expiry"], "stance": stance, "checks": checks, "trigger": trigger, "vix": vix_now,
        "reference": {"day": prev.isoformat(), "expiry": ref["expiry"]} if ref else None,
        "scenarios": [both_ways[side]] if side else [both_ways[1], both_ways[-1]],
        "read": _read(stance, checks, trigger, both_ways.get(side)), "notes": notes, "params": asdict(p),
    }
