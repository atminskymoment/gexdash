"""Bars the price-history feed has not published yet, built from trades.

Schwab's /pricehistory serves the current day's bars only from 07:00 ET.
The stretch before that -- the overnight session (20:00-04:00 ET, the
24-hour trading thinkorswim shows for QQQ, SPY and other eligible symbols)
and the first hours of pre-market -- comes later, with the whole day: on
2026-12-22 the newest QQQ bar before 07:00 was Monday's 19:59 all morning,
and at 10:27 the day still started at 07:00, while Monday's 20:00-07:00
had been filled in by 03:05 that morning. Meanwhile the quote carried
trades seconds old (the ``extended`` block overnight, the regular block
from 04:00). So the Chart view's extended-hours chart stood still from
20:00 while thinkorswim kept moving.

Each Chart view request therefore also reads the latest trade
(``get_last_trade``) and keeps it here, per symbol, on a :class:`Tape`.
Every bar-sized bucket that holds trades but has no bar from the feed gets
one built from them: open the first trade seen, close the last, high and low
the extremes seen, no volume. They are approximations -- a quote shows one
trade, so only the trades caught at each refresh count -- and the chart says
which bars they are. A bar from the feed always wins over one built here, so
once Schwab publishes those hours its own bars take over.

Nothing here talks to the network; ``server.py`` does the fetching.
"""

from __future__ import annotations

import threading
import time
from dataclasses import replace

import numpy as np

from .bars import PriceBars

__all__ = ["Tape", "TAPE", "NONE", "extend", "live_indices"]

#: How long a symbol's trades are kept. A session's 20:00-07:00 ET bars can
#: be missing from the feed until early the next morning, some 31 hours after
#: the session began, so two days leaves room.
KEEP_SECONDS = 48 * 3600
#: The least time between two quote reads for one symbol, however many
#: charts are asking.
MIN_READ_SECONDS = 5.0


class Tape:
    """The trades seen per symbol: ``[(epoch ms, price)]``, oldest first."""

    def __init__(self) -> None:
        self._trades: dict[str, list[tuple[int, float]]] = {}
        self._read_at: dict[str, float] = {}
        self._lock = threading.Lock()

    def due(self, key: str, now: float | None = None) -> bool:
        """Whether a quote read for ``key`` is due, and if so, claim it.
        ``now`` is ``time.monotonic()``'s clock."""
        now = time.monotonic() if now is None else now
        with self._lock:
            if now - self._read_at.get(key, -1e18) < MIN_READ_SECONDS:
                return False
            self._read_at[key] = now
            return True

    def add(self, key: str, at_ms: int, price: float, now_ms: int | None = None) -> None:
        """Record a trade. The same trade read twice is kept once, and one
        older than the newest kept is dropped: a quote's trade only moves on."""
        now_ms = int(time.time() * 1000) if now_ms is None else now_ms
        with self._lock:
            trades = self._trades.setdefault(key, [])
            if trades and at_ms <= trades[-1][0]:
                return
            trades.append((int(at_ms), float(price)))
            cutoff = now_ms - KEEP_SECONDS * 1000
            if trades[0][0] < cutoff:
                self._trades[key] = [t for t in trades if t[0] >= cutoff]

    def trades(self, key: str) -> list[tuple[int, float]]:
        with self._lock:
            return list(self._trades.get(key, ()))

    def clear(self) -> None:
        with self._lock:
            self._trades.clear()
            self._read_at.clear()


#: The server's tape, shared by every request.
TAPE = Tape()

#: No bars added.
NONE = np.array([], dtype="datetime64[s]")


def extend(bars: PriceBars, trades: list[tuple[int, float]]) -> tuple[PriceBars, np.ndarray]:
    """``bars`` plus a bar for each bucket of ``trades`` the feed has no bar for.

    Buckets are the bars' own size on the UTC clock, as the feed's are
    (whole-hour zone offsets keep them on ET's 5-minute marks). Returns the
    bars, a new object whenever any were added (the cached feed series is
    never changed), and the open times of the added bars (``datetime64[s]``).
    """
    if not trades or len(bars) == 0:
        return bars, NONE
    step = int(bars.interval_minutes) * 60
    have = set(bars.time.astype("datetime64[s]").astype("int64").tolist())
    built: dict[int, list[float]] = {}           # bucket open (s) -> [o, h, l, c]
    for at_ms, price in trades:
        start = (at_ms // 1000) // step * step
        if start in have:
            continue
        bar = built.get(start)
        if bar is None:
            built[start] = [price, price, price, price]
        else:
            bar[1] = max(bar[1], price)
            bar[2] = min(bar[2], price)
            bar[3] = price
    if not built:
        return bars, NONE

    starts = np.array(sorted(built), dtype="int64")
    added = starts.astype("datetime64[s]")
    ohlc = np.array([built[s] for s in starts.tolist()], dtype=float)
    time_all = np.concatenate([bars.time.astype("datetime64[s]"), added])
    order = np.argsort(time_all, kind="stable")
    merged = replace(
        bars,
        time=time_all[order],
        open=np.concatenate([bars.open, ohlc[:, 0]])[order],
        high=np.concatenate([bars.high, ohlc[:, 1]])[order],
        low=np.concatenate([bars.low, ohlc[:, 2]])[order],
        close=np.concatenate([bars.close, ohlc[:, 3]])[order],
        volume=np.concatenate([bars.volume, np.zeros(len(starts))])[order],
        meta={**(bars.meta or {}), "live_bars": len(starts)},
    )
    return merged, added


def live_indices(times: list[str], added: np.ndarray, minutes: int) -> list[int]:
    """Indices of the displayed bars (open times as ISO strings, oldest
    first) that hold any added bar. A coarser bar holds every added bar from
    its open to the next bar's, at most ``minutes`` later."""
    if len(added) == 0 or not times:
        return []
    opens = np.array(times, dtype="datetime64[s]").astype("int64")
    marks = np.sort(added.astype("datetime64[s]").astype("int64"))
    ends = np.minimum(np.r_[opens[1:], np.iinfo(np.int64).max], opens + minutes * 60)
    lo = np.searchsorted(marks, opens, side="left")
    hi = np.searchsorted(marks, ends, side="left")
    return np.flatnonzero(hi > lo).tolist()
