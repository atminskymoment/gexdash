"""Saves the day's option chains while the server runs.

The Playbook's charm check compares today with the previous afternoon, and by
the next morning that afternoon's options have expired and no feed still lists
them. So each trading day the index chains are fetched and stored twice: soon
after the open, in case gexdash is closed later, and again at 15:20 ET, the
time the check reads. The second replaces the first. Gamma History gains a
point from each day saved.

Nothing is scheduled in advance. The server asks every minute whether the
newest stored chain predates the latest of those two times, so one started
late, or on a laptop that slept, catches up at once. After 16:00 ET the day's
options are gone and it is too late. Holidays are not modelled: a chain saved
on one is never compared with, because no session's bars carry that date.

``GEXDASH_SAVE_CHAINS`` lists the symbols; ``off`` stops it.
"""

from __future__ import annotations

import logging
import os
from datetime import date, datetime, time, timedelta, timezone

from .chain import OptionChain
from .instruments import resolve
from .sessions import EXCHANGE_TZ
from .store import CachedProvider, ChainStore, _has_open_interest

__all__ = ["SLOTS", "ChainSaver", "saved_at", "saved_chain", "slot", "symbols"]

log = logging.getLogger("uvicorn.error")    # the server's own log, which the terminal shows

SLOTS = (time(9, 35), time(15, 20))         # ET
CLOSE = time(16, 0)
DEFAULT_SYMBOLS = "SPX,SPY,NDX,QQQ"
RETRY = timedelta(minutes=5)
#: The window every other fetch uses; a stored chain serves them all.
MAX_DTE = 60


def symbols() -> tuple[str, ...]:
    """The symbols to save, from ``GEXDASH_SAVE_CHAINS``."""
    raw = os.environ.get("GEXDASH_SAVE_CHAINS") or DEFAULT_SYMBOLS
    if raw.strip().lower() == "off":
        return ()
    return tuple(dict.fromkeys(s.strip().upper() for s in raw.split(",") if s.strip()))


def slot(now: datetime) -> datetime | None:
    """The latest save time already reached today, or None outside a trading
    day's hours."""
    now = now.astimezone(EXCHANGE_TZ)
    reached = [t for t in SLOTS if now.time() >= t]
    if now.weekday() >= 5 or not reached or now.time() >= CLOSE:
        return None
    return datetime.combine(now.date(), reached[-1], tzinfo=EXCHANGE_TZ)


def _fetched(store: ChainStore, key: str) -> datetime | None:
    index = store.snapshot_index(key)
    if not index:
        return None
    at = datetime.fromisoformat(index[-1][1])
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _saved(store: ChainStore, key: str, day: date) -> tuple[date, datetime] | None:
    for filed, fetched, _ in reversed(store.snapshot_index(key)):
        at = datetime.fromisoformat(fetched)
        et = (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).astimezone(EXCHANGE_TZ)
        if et.date() == day and et.time() < CLOSE:
            return filed, et
        if et.date() < day:
            break
    return None


def saved_at(store: ChainStore, key: str, day: date) -> datetime | None:
    """When ``key``'s chain for trading day ``day`` was stored, if it was
    before that day's options expired."""
    found = _saved(store, key, day)
    return found[1] if found else None


def saved_chain(store: ChainStore, key: str, day: date) -> OptionChain | None:
    """The chain :func:`saved_at` is about. Asked for by day, because the
    newest one stored may be from that evening or the weekend."""
    found = _saved(store, key, day)
    chain = store.load(key, found[0]) if found else None
    return chain if chain is not None and _has_open_interest(chain) else None


class ChainSaver:
    """Fetches and stores whichever chains are due. Blocking: run it in a thread."""

    def __init__(self) -> None:
        self._wait: dict[str, datetime] = {}

    def run(self, provider: CachedProvider, now: datetime | None = None) -> list[str]:
        """Save every chain that is due and return the symbols saved.

        Goes around the provider's cache, which would hand back this morning's
        chain at 15:20, and outside the server's chain lock, so the dashboard
        is not held up while SPX's thousands of contracts arrive. A failure is
        logged and tried again after :data:`RETRY`."""
        now = now or datetime.now(timezone.utc)
        at = slot(now)
        if at is None or provider.name == "mock":
            return []
        saved = []
        for key in symbols():
            if key in self._wait and now < self._wait[key]:
                continue
            try:
                inst = resolve(key)
                last = _fetched(provider.store, inst.key)
                if last is not None and last >= at:
                    continue
                self._wait[key] = now + RETRY
                chain = provider.provider.get_chain(inst, max_dte=MAX_DTE)
                if not _has_open_interest(chain):
                    log.warning("Option chain for %s not saved: it came without open interest. Trying again in 5 minutes.", key)
                    continue
                # After an early close the day's options are already gone.
                # The morning's chain still has them, so it is the one to keep.
                old = provider.store.load(inst) if last is not None and last.astimezone(EXCHANGE_TZ).date() == at.date() else None
                if old is not None and old.expiry.min() < chain.expiry.min():
                    self._wait[key] = now + timedelta(hours=1)
                    continue
                provider.store.save(chain, provider=provider.name)
            except Exception as exc:        # one symbol failing must not cost the others
                log.warning("Option chain for %s not saved: %s. Trying again in 5 minutes.", key, str(exc)[:200])
                continue
            self._wait.pop(key, None)
            saved.append(key)
        if saved:
            log.info("Saved today's option chains: %s", ", ".join(saved))
        return saved
