"""P-bars: candles whose long wick is one stray print, and what became of them.

A p-bar's wick tip is read as a price the market will trade at again. This
module finds p-bars, follows each one until normal trading reaches its tip
(closed) or ten trading days pass (expired), and places them on a chart's bars
for the Chart view's P-Bars pane.

They are always found on 5-minute bars with extended hours, whatever the chart
shows: that is the bar size the rules were measured on, most p-bars print
outside regular hours, and a target should not come and go with the bar size.

The chances are a random walk's: distance, volatility and time left. They are
how often any price that far away is reached, not evidence that the wick pulls
price toward it. The 4-hour one is given for both sides, the target and the
same distance the other way, because which comes first is close to even.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone

import numpy as np

from .sessions import EXCHANGE_TZ, session_dates

__all__ = ["BAR_MINUTES", "PBarParams", "RULES", "find", "place", "touch_chance"]

#: The bar size p-bars are found on.
BAR_MINUTES = 5


@dataclass(frozen=True)
class PBarParams:
    """Every threshold, echoed in the payload."""

    typical_bars: int = 20          # bars behind the typical close-to-close move
    min_wick_x: float = 5.0         # wick / typical move
    min_wick_pct: float = 0.30      # wick, % of price
    min_wick_share: float = 0.70    # wick / the candle's whole range
    max_neighbor: float = 0.50      # how far up the wick the next-door bars may reach
    #: Milder stray wicks: never a p-bar, but not price reaching a level either.
    loose_wick_x: float = 4.0
    loose_wick_pct: float = 0.15
    active_sessions: int = 10       # trading days a p-bar stays active
    vol_bars: int = 1000            # bars behind the daily volatility
    vol_scale: float = 1.031        # fitted on ordinary bars of the design symbols
    #: The 4-hour chance (:class:`_Travel`), fitted on 30 symbols.
    soon_bars: int = 48             # four trading hours
    soon_sessions: int = 30         # history behind the time-of-day profile
    soon_scale: float = 0.96
    busy_power: float = 0.40        # weight of how busy the last bars are for the hour
    soon_shift: float = -0.214      # correction curve, on the log-odds
    soon_slope: float = 0.792
    #: Hourly moves this small against 5-minute ones are prices bouncing between
    #: quotes, not travel; no chance is given.
    min_travel: float = 0.60


RULES: list[dict[str, str]] = [
    {"key": "pbar", "name": "P-Bars",
     "text": "A 5-minute candle (extended hours included) with a wick at least 5 × the typical "
             "close-to-close move of the 20 bars before it, 0.30% of price and 70% of the candle, "
             "while the bars on both sides reach no more than half way up that wick. The tip is the "
             "target. A line up (blue) is a target above, down (red) one below. An open p-bar's line "
             "is the move left from the current price to the target, so it shortens as price gets "
             "there; a closed or expired one's is the move it called for when it opened. Closed: "
             "normal trading reached the tip, counted in trading days from the p-bar. Expired: not "
             "reached in 10 trading days."},
    {"key": "pbar_chance", "name": "P-Bars %",
     "text": "By day 10: the chance of a touch in the trading days left, from distance, volatility "
             "and time only. Ordinary prices that far away are reached about as often, so it is not an edge."},
    {"key": "pbar_4h", "name": "P-Bars 4h",
     "text": "The chance that price touches the target in the next 4 trading hours, and the chance "
             "that it reaches the opposite level: the same distance the other way from where the "
             "p-bar opened. From the distance, how far this symbol usually travels at this time of "
             "day, its volatility now and how busy the last 20 bars are. Both start equal, since "
             "the wick's direction says little about which comes first, and part as price moves."},
]


def touch_chance(tip: float, price: float, daily_vol: float, sessions_left: float,
                 *, scale: float = PBarParams.vol_scale) -> float:
    """Chance in % (1 to 99) that price touches ``tip`` in the time left."""
    x = abs(math.log(tip / price)) / (scale * daily_vol * math.sqrt(max(0.02, sessions_left)))
    return min(99.0, max(1.0, 100.0 * math.erfc(x / math.sqrt(2.0))))


def daily_vol(close: np.ndarray, per_day: float, p: PBarParams) -> float:
    """A session's typical move (log), from the last ``vol_bars`` bars; 0.0
    with under 100 of them."""
    returns = np.diff(np.log(close))[-p.vol_bars:] if len(close) > 1 else np.array([])
    return math.sqrt(float(np.mean(returns ** 2)) * per_day) if len(returns) >= 100 else 0.0


class _Travel:
    """How far price usually travels in the next four trading hours.

    The symbol's own average 5-minute move by time of day, over the last
    ``soon_sessions`` sessions, shares out its current daily variance; the sum
    over the next four hours' slots is raised or lowered by how busy the last
    bars are for the hour. Closed hours have no slot, so four hours from a
    Friday evening run into the next session. Only bars up to ``j`` are used.
    """

    def __init__(self, times, close, dn, p: PBarParams):
        self.p, self.dn, self.log = p, dn, np.log(close)
        self.r = np.diff(self.log, prepend=self.log[:1])
        epoch = np.asarray(times).astype("datetime64[s]").astype("int64")
        local = [datetime.fromtimestamp(int(t), tz=EXCHANGE_TZ) for t in epoch]
        self.slot = np.array([(t.hour * 60 + t.minute) // BAR_MINUTES for t in local], dtype=int)
        self.jumpy = False          # set when a bar asked about had bouncing prices

    def sigma(self, j: int) -> float | None:
        """The typical move (log) after bar ``j``; None without enough history
        or when the prices are too jumpy to measure one."""
        p, r = self.p, self.r
        a = int(np.searchsorted(self.dn, self.dn[j] - p.soon_sessions + 1))
        sessions = int(self.dn[j] - self.dn[a]) + 1
        if j - a < p.vol_bars or sessions < 8:
            return None
        past, slots = r[a + 1:j + 1], self.slot[a + 1:j + 1]
        square = float(np.mean(past ** 2))
        if square <= 0:
            return None
        hourly = self.log[a + 12:j + 1] - self.log[a:j + 1 - 12]
        if float(np.mean(hourly ** 2)) / (12 * square) < p.min_travel:
            self.jumpy = True
            return None
        day = 24 * 60 // BAR_MINUTES
        count = np.bincount(slots, minlength=day)
        live = count >= sessions / 3
        move = np.bincount(slots, np.abs(past), day) / np.maximum(count, 1)
        ahead = [s for s in (self.slot[j] + 1 + np.arange(day)) % day if live[s]][:p.soon_bars]
        behind = [s for s in (self.slot[j] - np.arange(day)) % day if live[s]][:p.typical_bars]
        per_day = (j - a) / sessions
        daily = float(np.mean(r[j - p.vol_bars + 1:j + 1] ** 2)) * per_day
        share = float((move[ahead] ** 2).sum() / (move[live] ** 2).sum())
        if daily <= 0 or share <= 0:
            return None
        now = max(float(np.mean(np.abs(r[j - p.typical_bars + 1:j + 1]))), 1e-9)
        usual = max(float(move[behind].mean()), 1e-9) * math.sqrt(daily / (square * per_day))
        busy = min(1.5, max(-1.5, math.log(now / usual)))
        return math.sqrt(daily * share) * math.exp(p.busy_power * busy)

    def chance(self, level: float, price: float, sigma: float | None) -> float | None:
        """Chance in % that price touches ``level`` in those four hours."""
        if sigma is None:
            return None
        p = self.p
        x = abs(math.log(level / price)) / (p.soon_scale * sigma)
        raw = min(0.998, max(0.002, math.erfc(x / math.sqrt(2.0))))
        odds = p.soon_shift + p.soon_slope * math.log(raw / (1 - raw))
        return round(100 / (1 + math.exp(-odds)), 1)


def _stray(o, h, l, c, side: int, p: PBarParams, min_x: float, min_pct: float) -> np.ndarray:
    """Bars whose wick on ``side`` (+1 up, -1 down) stands alone. The last bar
    is never one: it takes the bar after to tell."""
    n = len(c)
    out = np.zeros(n, dtype=bool)
    k = p.typical_bars
    if n < k + 3:
        return out
    moves = np.concatenate([[0.0], np.cumsum(np.abs(np.diff(c)))])     # moves[i]: sum of steps up to bar i
    i = np.arange(k + 1, n - 1)
    typical = (moves[i - 1] - moves[i - 1 - k]) / k
    body = np.maximum(o, c) if side > 0 else np.minimum(o, c)
    tip = h if side > 0 else l
    wick = side * (tip[i] - body[i])
    out[i] = ((wick > 0) & (typical > 0) & (wick >= min_x * typical) & (wick >= min_pct / 100 * c[i])
              & (wick >= p.min_wick_share * (h[i] - l[i]))
              & (side * (tip[i - 1] - body[i]) <= p.max_neighbor * wick)
              & (side * (tip[i + 1] - body[i]) <= p.max_neighbor * wick))
    return out


def _trading_days(times, shift_hours: float) -> list[date]:
    """Each bar's session date, a weekend one moved to the Monday it opens."""
    out = []
    for d in session_dates(times, shift_hours):
        while d.weekday() >= 5:
            d += timedelta(days=1)
        out.append(d)
    return out


def find(bars, *, shift_hours: float, params: PBarParams | None = None,
         now: datetime | None = None) -> dict:
    """Every p-bar in 5-minute ``bars`` and its state at the last one.

    ``shift_hours`` is the session's date shift (``technicals.SESSIONS``).
    Each item: ``side`` up/down, ``tip`` (the target), ``ref`` (the close that
    confirmed it), ``move`` (tip - ref), ``time``, ``status``
    open/closed/expired, ``days`` in trading days from the p-bar to its close,
    its expiry or the last bar, ``end_time`` (null while open), ``chance`` (%
    while open) and ``forming`` (the confirming bar has not closed yet).

    ``opp`` is the opposite level, the same distance the other way from
    ``ref``; ``opp_time`` and ``opp_days`` say when price got there, if it did
    before the p-bar ended. ``opp_move_4h`` is how far price went against the
    target in the first four trading hours after the p-bar (the ``soon_bars``
    after the confirming bar), in % of the way from ``ref`` to ``opp``: 0 if it
    never went against it, 100 or more if it got there.
    ``opp_move_4h_price`` is the furthest price, and ``opp_move_4h_partial``
    true while the four hours are not over. ``chance_4h`` and ``opp_chance_4h`` are the chances
    of a touch in the next four trading hours while open, ``chance_4h_start``
    what it was when the p-bar was confirmed (the same for both sides).
    ``jumpy`` is true when the prices are too erratic to give any chance.
    """
    p = params or PBarParams()
    o, h, l, c = (np.asarray(a, dtype=float) for a in (bars.open, bars.high, bars.low, bars.close))
    n = len(c)
    days = _trading_days(bars.time, shift_hours)
    order = {d: k for k, d in enumerate(sorted(set(days)))}
    dn = np.array([order[d] for d in days], dtype=int)
    top, bottom = np.maximum(o, c), np.minimum(o, c)
    # Where normal trading went: stray wicks cut back to the candle's body.
    # The last bar's wicks cannot be judged yet, so only its body counts.
    reach = {1: np.where(_stray(o, h, l, c, 1, p, p.loose_wick_x, p.loose_wick_pct), top, h),
             -1: np.where(_stray(o, h, l, c, -1, p, p.loose_wick_x, p.loose_wick_pct), bottom, l)}
    if n:
        reach[1][-1], reach[-1][-1] = top[-1], bottom[-1]

    per_day = n / max(len(order), 1)
    vol = daily_vol(c, per_day, p)
    now_s = (now or datetime.now(timezone.utc)).timestamp()
    last_open = int(bars.time[-1].astype("datetime64[s]").astype("int64")) if n else 0

    found = sorted((int(i), s) for s in (1, -1)
                   for i in np.flatnonzero(_stray(o, h, l, c, s, p, p.min_wick_x, p.min_wick_pct)))
    travel = _Travel(bars.time, c, dn, p) if n else None
    sigma_now = travel.sigma(n - 1) if n else None
    jumpy = bool(n and travel.jumpy)

    items: list[dict] = []
    seen: list[tuple[int, float, int]] = []
    for i, s in found:
        tip, ref = float(h[i] if s > 0 else l[i]), float(c[i + 1])
        # The same print reported twice is one p-bar.
        if any(s == s2 and abs(tip / t2 - 1) < 0.0005 and dn[i] - d2 <= 1 for s2, t2, d2 in seen):
            continue
        seen.append((s, tip, int(dn[i])))
        if s * (tip - ref) <= 0:
            continue
        stop = int(np.searchsorted(dn, dn[i] + p.active_sessions, side="right"))
        hits = np.flatnonzero(s * (reach[s][i + 2:stop] - tip) >= 0)
        item = {"side": "up" if s > 0 else "down", "tip": tip, "ref": ref, "move": tip - ref,
                "time": str(bars.time[i]), "end_time": None, "chance": None,
                "opp": ref * ref / tip, "opp_time": None, "opp_days": None,
                "chance_4h": None, "opp_chance_4h": None,
                "opp_move_4h": None, "opp_move_4h_price": None, "opp_move_4h_partial": None,
                "chance_4h_start": travel.chance(tip, ref, travel.sigma(i + 1)),
                "forming": i + 1 == n - 1 and now_s < last_open + BAR_MINUTES * 60}
        if len(hits):
            j = i + 2 + int(hits[0])
            item |= {"status": "closed", "days": int(dn[j] - dn[i]), "end_time": str(bars.time[j])}
        elif stop < n:
            item |= {"status": "expired", "days": p.active_sessions, "end_time": str(bars.time[stop - 1])}
        else:
            item |= {"status": "open", "days": int(dn[-1] - dn[i]),
                     "chance_4h": travel.chance(tip, float(c[-1]), sigma_now)}
            if vol > 0 and not jumpy:
                left = p.active_sessions - (n - 1 - i) / per_day
                item["chance"] = round(touch_chance(tip, float(c[-1]), vol, left, scale=p.vol_scale), 1)
        until = i + 2 + int(hits[0]) if len(hits) else stop
        away = np.flatnonzero(s * (item["opp"] - reach[-s][i + 2:until]) >= 0)
        if len(away):
            j = i + 2 + int(away[0])
            item |= {"opp_time": str(bars.time[j]), "opp_days": int(dn[j] - dn[i])}
        elif item["status"] == "open":
            item["opp_chance_4h"] = travel.chance(item["opp"], float(c[-1]), sigma_now)
        # The first four trading hours: how far normal trading went the other
        # way, measured like the opposite level's touch above (stray wicks cut
        # back), so 100% or more there means it was reached in them.
        first = reach[-s][i + 2:i + 2 + p.soon_bars]
        if len(first):
            far = float(first.min() if s > 0 else first.max())
            item |= {"opp_move_4h": round(100.0 * max(0.0, s * (ref - far)) / (s * (ref - item["opp"])), 1),
                     "opp_move_4h_price": far, "opp_move_4h_partial": len(first) < p.soon_bars}
        items.append(item)
    return {"items": items, "jumpy": jumpy, "price": float(c[-1]) if n else None,
            "since": str(bars.time[0]) if n else None, "params": asdict(p)}


def place(items: list[dict], *, times, high, low, kind: str, minutes: int | None,
          shift_hours: float) -> list[dict]:
    """``items`` with ``i`` and ``end_i``, their slots on a chart's bars.

    ``i`` is -1 for a p-bar from before the first bar; one that had also ended
    by then is left out. ``end_i`` is the last bar while a p-bar is open. A
    time the chart has no bar for (pre-market on regular hours) goes to the
    next bar.
    """
    n = len(times)
    if n == 0:
        return []
    if kind == "minute":
        opens = np.asarray(times).astype("datetime64[s]").astype("int64")
        size = 60 * (minutes or 1)

        def slot(stamp: str, side: int, tip: float, first_touch: bool) -> int:
            t = int(np.datetime64(stamp, "s").astype("int64"))
            if size < BAR_MINUTES * 60:
                a, b = (int(np.searchsorted(opens, t + d)) for d in (0, BAR_MINUTES * 60))
                if t >= opens[0] and b > a:
                    # Finer bars: the one that made the tip, or first reached it.
                    far = side * np.asarray(high if side > 0 else low)[a:b]
                    touched = np.flatnonzero(far >= side * tip)
                    return a + int(touched[0] if first_touch and len(touched) else np.argmax(far))
            k = int(np.searchsorted(opens, t, side="right")) - 1
            return k if k < 0 or t < opens[k] + size else min(k + 1, n - 1)
    else:
        stamps = [date.fromisoformat(str(t)[:10]) for t in times]

        def slot(stamp: str, side: int, tip: float, first_touch: bool) -> int:
            d = _trading_days(np.array([stamp], dtype="datetime64[s]"), shift_hours)[0]
            return sum(1 for x in stamps if x <= d) - 1

    out = []
    for it in items:
        s = 1 if it["side"] == "up" else -1
        end = n - 1 if it["end_time"] is None else slot(it["end_time"], s, it["tip"], True)
        if end < 0:
            continue
        out.append({**it, "i": min(slot(it["time"], s, it["tip"], False), end), "end_i": end})
    return out
