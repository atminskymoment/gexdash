"""Schwab Trader API provider.

Free with a Schwab brokerage account, and it is the same data that backs
thinkorswim. That makes it the natural starting point -- and its limits are
the natural reason to graduate later: it is a brokerage API with rate limits,
not a market-data firehose, so chain-wide polling lands in the seconds, not
milliseconds. For tier A that is fine, because open interest only changes once
a day anyway.

Setup
-----
1. Register an app at https://developer.schwab.com (Market Data Production).
2. Set the callback URL to ``https://127.0.0.1:8182`` (must be https).
3. Export credentials::

       export SCHWAB_APP_KEY=...
       export SCHWAB_APP_SECRET=...
       export SCHWAB_CALLBACK_URL=https://127.0.0.1:8182

4. Run ``python -m gexdash.providers.schwab login`` and paste the redirect URL.

Tokens: the access token lasts 30 minutes and is refreshed automatically. The
refresh token lasts 7 days, after which ``login`` must be run again -- Schwab
provides no way around that re-consent.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
import webbrowser
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx

from ..bars import PriceBars, build_bars
from ..breadth import BreadthSnapshot, build_snapshot, BREADTH_SYMBOLS
from ..chain import OptionChain, build_chain
from ..sessions import EXCHANGE_TZ, exchange_today, previous_session
from .. import instruments as _instruments
from ..instruments import Instrument
from .base import BreadthUnavailable, NotAuthenticated, PriceHistoryUnavailable, ProviderError

AUTH_URL = "https://api.schwabapi.com/v1/oauth/authorize"
TOKEN_URL = "https://api.schwabapi.com/v1/oauth/token"
BASE_URL = "https://api.schwabapi.com/marketdata/v1"

def default_token_path() -> Path:
    """Where the token lives, resolved per call.

    A module-level constant would bind GEXDASH_HOME at import, which makes
    the setting un-overridable afterwards -- and, less obviously, let the
    test suite read the developer's real token instead of a temporary one.
    """
    return Path(os.environ.get("GEXDASH_HOME", Path.home() / ".gexdash")) / "schwab_token.json"

log = logging.getLogger(__name__)

#: Breadth metrics where a literal 0.0 means "not populated" rather than a
#: reading. TICK is deliberately excluded -- zero is a legitimate TICK.
_ZERO_MEANS_MISSING = frozenset({"advancing", "declining", "net", "up_volume", "down_volume", "trin"})

#: Schwab returns this in numeric fields when a value is unavailable.
_SENTINEL = -999.0

#: A second, undocumented sentinel seen on the breadth feed: 92233720368.54776
#: is Java's Long.MAX_VALUE scaled by 1e8, i.e. an unset 64-bit field rather
#: than a quantity. Observed live on $UVOL, where taking it at face value
#: would report 92 billion shares of advancing volume and poison every ratio
#: derived from it.
_LONG_MAX_SENTINELS = (9223372036854775807.0, 92233720368.54776)
_SENTINEL_REL_TOL = 1e-9


def _clean(value, default=None):
    """Map Schwab's -999.0 / NaN sentinels onto None."""
    if value is None:
        return default
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    if f == _SENTINEL or f != f:  # sentinel or NaN
        return default
    for sentinel in _LONG_MAX_SENTINELS:
        if abs(f - sentinel) <= abs(sentinel) * _SENTINEL_REL_TOL:
            return default
    return f


#: CME contract months, January to December.
_MONTH_CODES = "FGHJKMNQUVXZ"


def _quote_node(data: dict, symbol: str) -> dict | None:
    """The ``/quotes`` entry for ``symbol``, or None.

    Schwab answers a futures root under its active contract, not under the
    key that was asked for: ``/ES`` comes back as ``/ESH27`` (checked live on
    2026-12-20, with ``/NQ`` as ``/NQH27``). So a root falls back to the one
    entry spelled root + month code + year. Nothing looser: a loose match can
    return another security (bare ``ES`` is Eversource Energy).
    """
    node = data.get(symbol)
    if isinstance(node, dict):
        return node
    if symbol.startswith("/"):
        dated = re.compile(re.escape(symbol) + f"[{_MONTH_CODES}]\\d{{1,2}}")
        for key, node in data.items():
            if isinstance(node, dict) and dated.fullmatch(key):
                return node
    return None


def _newest_trade(node: dict) -> tuple[float, int] | None:
    """The latest trade in a ``/quotes`` entry, as (price, epoch ms), or None.

    The ``quote`` block's ``lastPrice`` stops at 20:00 ET. Trades in the
    overnight session (20:00-04:00 ET, the 24-hour trading thinkorswim shows
    for QQQ, SPY and other eligible symbols) are in the ``extended`` block
    instead. Checked 2026-12-22: at 03:07 ET QQQ's ``quote`` last traded
    Monday 19:59:58 and its ``extended`` block 3 seconds earlier, 0.79%
    lower, in line with /NQ; at 06:09 ``quote`` was trading again and
    ``extended`` had stopped at 03:59:56. So this takes whichever block
    traded last.
    """
    best: tuple[float, int] | None = None
    for block in ("quote", "extended"):
        fields = node.get(block) or {}
        price = _clean(fields.get("lastPrice"))
        at = fields.get("tradeTime")
        if price and isinstance(at, (int, float)) and at > 0 and (best is None or at > best[1]):
            best = (price, int(at))
    return best


#: How recently an equity's book must have changed to count as current
#: outside Schwab's hours for the day (:func:`_equity_sessions`): from 04:00
#: to the 07:00 pre-market start, and in the overnight session, where the
#: book of a symbol that trades there changes every few seconds.
BOOK_FRESH_SECONDS = 120

#: Seconds before a failed market-hours read is tried again.
_HOURS_RETRY_SECONDS = 300.0


def _size(value) -> int | None:
    """A bid or ask size, or None when Schwab sends none."""
    size = _clean(value)
    return int(size) if size is not None and size >= 0 else None


def _newest_book(node: dict) -> dict | None:
    """The best bid and ask in a ``/quotes`` entry, from whichever of its
    ``quote`` and ``extended`` blocks quoted last; None when neither has
    one, as for an index (``$SPX`` carries no bid or ask).

    ``extended`` is the overnight session's book, 20:00-04:00 ET (see
    :func:`_newest_trade`). Checked 2026-12-22 at 17:15 ET: it still held
    03:59:59's quote while ``quote`` carried the after-hours book. Sizes are
    shares, contracts for futures: QQQ's 80 and 280 at $670 are whole 40-share
    lots, and the overnight book's 127 and 1 are no lot at all.
    """
    best: dict | None = None
    for block in ("quote", "extended"):
        fields = node.get(block) or {}
        bid, ask = _clean(fields.get("bidPrice")), _clean(fields.get("askPrice"))
        if not bid and not ask:
            continue
        stamps = (fields.get(k) for k in ("quoteTime", "bidTime", "askTime"))
        at = max((int(s) for s in stamps if isinstance(s, (int, float)) and s > 0), default=0)
        if best is None or at > best["at_ms"]:
            best = {"bid": bid or None, "ask": ask or None,
                    "bid_size": _size(fields.get("bidSize")), "ask_size": _size(fields.get("askSize")),
                    "at_ms": at, "overnight": block == "extended"}
    return best


def _equity_sessions(data: dict) -> list[tuple[int, int]]:
    """A day's equity sessions from ``/markets``, as (start, end) epoch ms.

    Pre-market, regular and after-hours; none on a holiday, where ``isOpen``
    is false. Checked 2026-12-22: 07:00-09:30, 09:30-16:00 and 16:00-20:00
    ET; on 24 December the regular session ends at 13:00 and after-hours at
    17:00, and 25 December is closed. Its futures hours are not used: they
    read an hour early (ES "16:00-17:00" for the daily break, which runs
    17:00-18:00 ET).
    """
    out: list[tuple[int, int]] = []
    for market in (data.get("equity") or {}).values():
        if not isinstance(market, dict) or not market.get("isOpen"):
            continue
        for spans in (market.get("sessionHours") or {}).values():
            for span in spans or ():
                try:
                    start, end = (datetime.fromisoformat(span[k]) for k in ("start", "end"))
                except (KeyError, TypeError, ValueError):
                    continue
                out.append((int(start.timestamp() * 1000), int(end.timestamp() * 1000)))
    return out


def book_state(book: dict, *, status: str, future: bool, sessions: list[tuple[int, int]] | None,
               now_ms: int) -> str:
    """Whether a book is current: "open", "closed" (the last one quoted
    before the market closed) or "halted".

    Futures say so themselves: their ``securityStatus`` reads "Closed" in the
    daily break and at weekends (checked 2026-12-22 at 17:15 ET on /ESH27).
    An equity's still reads "Normal" after the close, so an equity's book is
    current inside the day's ``sessions``, and outside them -- or when they
    could not be read -- while it has changed in the last
    :data:`BOOK_FRESH_SECONDS`. The overnight book goes by that age alone.
    """
    status = status.lower()
    fresh = now_ms - book["at_ms"] <= BOOK_FRESH_SECONDS * 1000
    if status == "halted":
        return "halted"
    if book["overnight"]:
        return "open" if fresh else "closed"
    if status == "closed":
        return "closed"
    if future:
        return "open"
    within = any(start <= now_ms < end for start, end in sessions or ())
    return "open" if within or fresh else "closed"


#: What a futures chain request gets. thinkorswim trades options on futures;
#: the market-data API does not serve them.
_FUTURES_CHAIN_REFUSED = (
    "Schwab's API does not serve options on futures: it refuses the {symbol} chain (400). "
    "The quote and the price charts work. For exposure use the cash index or the ETF: "
    "SPX or SPY for ES, NDX or QQQ for NQ."
)


class SchwabAuth:
    """OAuth2 token lifecycle with on-disk persistence."""

    #: Seconds a failed refresh is answered from memory; see ``_refresh_failed``.
    REFRESH_FAILURE_HOLD = 60.0

    def __init__(
        self,
        app_key: str | None = None,
        app_secret: str | None = None,
        callback_url: str | None = None,
        token_path: Path | None = None,
    ) -> None:
        self.app_key = app_key or os.environ.get("SCHWAB_APP_KEY", "")
        self.app_secret = app_secret or os.environ.get("SCHWAB_APP_SECRET", "")
        self.callback_url = callback_url or os.environ.get("SCHWAB_CALLBACK_URL", "https://127.0.0.1:8182")
        self.token_path = Path(token_path) if token_path else default_token_path()
        self._token: dict | None = None
        #: One refresh at a time. The server fetches from worker threads (the
        #: P-Bars scan six at once), and when the access token lapses each
        #: would refresh and write the file together; see :meth:`_save`.
        self._refresh_lock = threading.Lock()
        #: (monotonic time, refresh token, error) of the last refresh that
        #: failed. For :data:`REFRESH_FAILURE_HOLD` seconds the same error is
        #: given again without asking Schwab: otherwise every thread that
        #: waited on the lock repeats the refused request in turn.
        self._refresh_failed: tuple[float, str | None, ProviderError] | None = None

    # ------------------------------------------------------------------

    @property
    def configured(self) -> bool:
        """True when the app key and secret are both set. Says nothing about
        whether a token exists -- see :meth:`status`."""
        return bool(self.app_key and self.app_secret)

    def _basic_header(self) -> str:
        raw = f"{self.app_key}:{self.app_secret}".encode()
        return "Basic " + base64.b64encode(raw).decode()

    #: Schwab refresh tokens live 7 days and CANNOT be renewed programmatically
    #: -- the only way past it is another browser consent. Tracked so the
    #: deadline is visible in advance rather than discovered by a failed call.
    REFRESH_TOKEN_LIFETIME_DAYS = 7

    def _save(self, token: dict, *, new_consent: bool = False) -> None:
        """Write a token response to disk (mode 0600) and stamp both clocks.

        ``expires_at`` is set 60 s before the access token really lapses, so
        it is refreshed early rather than used at the edge. The refresh
        token's clock restarts only on a new consent.
        """
        token["expires_at"] = time.time() + float(token.get("expires_in", 1800)) - 60

        # The refresh token's clock starts at consent and is NOT reset by
        # refreshing the access token, so carry the original timestamp
        # forward. Resetting it here would quietly hide the real deadline.
        if new_consent:
            token["refresh_issued_at"] = time.time()
        elif "refresh_issued_at" not in token:
            # Read the prior stamp from DISK, not just the in-memory cache.
            # Depending on self._token being populated is an implicit
            # precondition, and when it is not met the clock silently resets
            # to "7 days left" forever -- hiding the exact deadline this is
            # here to expose.
            prior = (self._load() or {}).get("refresh_issued_at")
            token["refresh_issued_at"] = prior or time.time()
        token["refresh_expires_at"] = (
            token["refresh_issued_at"] + self.REFRESH_TOKEN_LIFETIME_DAYS * 86400
        )

        # Written whole or not at all: to a private temporary file, then
        # renamed over the old one. Two threads writing the file in place at
        # once left one token with the end of the other after it (2026-12-20),
        # which reads as "not logged in" on the next start.
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".schwab_token.", dir=self.token_path.parent)
        try:
            with os.fdopen(fd, "w") as fh:      # mkstemp creates it 0600
                fh.write(json.dumps(token, indent=2))
            os.replace(tmp, self.token_path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        self.token_path.chmod(0o600)

        # Under sudo (the privileged-port login path) this file would be
        # owned by root and unreadable by the normal app.
        from ..config import restore_sudo_ownership
        restore_sudo_ownership(self.token_path, self.token_path.parent)

        self._token = token
        self._refresh_failed = None

    def status(self) -> dict:
        """Authentication state, safe to print. No secret material."""
        token = self._load()
        now = time.time()
        if not token:
            return {
                "configured": self.configured,
                "authenticated": False,
                "token_path": str(self.token_path),
                # Included even with no token: a callback mismatch is the most
                # common reason there IS no token, so this is precisely when
                # you want to see it.
                "callback_url": self.callback_url,
                "detail": "not connected -- open /connect, or run `python -m gexdash.providers.schwab login`",
            }

        access_left = token.get("expires_at", 0) - now
        refresh_left = token.get("refresh_expires_at", 0) - now
        return {
            "configured": self.configured,
            "authenticated": refresh_left > 0,
            "token_path": str(self.token_path),
            "access_token_valid": access_left > 0,
            "access_expires_in_minutes": round(access_left / 60, 1),
            "refresh_expires_in_days": round(refresh_left / 86400, 2),
            "refresh_expired": refresh_left <= 0,
            "callback_url": self.callback_url,
            "detail": (
                "refresh token expired -- re-run `python -m gexdash.providers.schwab login`"
                if refresh_left <= 0
                else f"re-login needed within {refresh_left / 86400:.1f} days"
            ),
        }

    def _load(self) -> dict | None:
        """The token, or None if none is stored or the file is not valid JSON.

        Once loaded it is held in memory and the file is not read again, so a
        token written later by another process (a CLI ``login`` while the
        server runs) is not seen by this instance.
        """
        if self._token is not None:
            return self._token
        if not self.token_path.exists():
            return None
        try:
            self._token = json.loads(self.token_path.read_text())
        except json.JSONDecodeError:
            return None
        return self._token

    # ------------------------------------------------------------------

    def authorize_url(self) -> str:
        """The browser consent URL for this app.

        Approving it redirects to ``callback_url`` with a single-use
        ``?code=`` for :meth:`exchange_code`. The callback is inserted
        verbatim, not percent-encoded.
        """
        return f"{AUTH_URL}?client_id={self.app_key}&redirect_uri={self.callback_url}"

    def exchange_code(self, redirected_url: str) -> dict:
        """Exchange the ``code`` in a pasted redirect URL for tokens."""
        qs = parse_qs(urlparse(redirected_url).query)
        code = qs.get("code", [None])[0]
        if not code:
            raise ProviderError(f"no ?code= found in {redirected_url!r}")
        return self.exchange_code_value(code)

    def redirect_candidates(self) -> list[str]:
        """The configured callback first, then trailing-slash variants.

        Schwab's *authorize* endpoint tolerates a trailing-slash difference
        while its *token* endpoint does not, so a callback that sails through
        step 1 can fail step 2 with a bare "invalid_grant" that names nothing.
        Trying the variants against one code beats one browser round-trip per
        guess -- a rejected redirect_uri does not consume the code.
        """
        base = self.callback_url
        variants = [base, base.rstrip("/"), base.rstrip("/") + "/"]
        seen, out = set(), []
        for v in variants:
            if v and v not in seen:
                seen.add(v)
                out.append(v)
        return out

    def exchange_code_value(self, code: str, *, redirect_uri: str | None = None) -> dict:
        """Exchange an already-extracted authorization code for tokens."""
        resp = httpx.post(
            TOKEN_URL,
            headers={
                "Authorization": self._basic_header(),
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri or self.callback_url,
            },
            timeout=30,
        )
        if resp.status_code != 200:
            raise ProviderError(f"token exchange failed [{resp.status_code}]: {resp.text}")
        token = resp.json()
        self._save(token, new_consent=True)   # starts the 7-day clock
        return token

    def refresh(self) -> dict:
        """Trade the stored refresh token for a new access token, and save it.

        Raises :class:`NotAuthenticated` when no refresh token is stored or
        Schwab refuses it -- almost always the 7-day expiry, which only a new
        browser consent fixes. The refresh token's clock is carried forward.
        """
        token = self._load()
        if not token or "refresh_token" not in token:
            raise NotAuthenticated("no refresh token on disk; run `python -m gexdash.providers.schwab login`")

        try:
            resp = httpx.post(
                TOKEN_URL,
                headers={
                    "Authorization": self._basic_header(),
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                data={"grant_type": "refresh_token", "refresh_token": token["refresh_token"]},
                timeout=30,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"token refresh failed: {type(exc).__name__}: {exc}") from exc
        if resp.status_code != 200:
            age = ""
            issued = (token or {}).get("refresh_issued_at")
            if issued:
                age = f" The refresh token was issued {(time.time() - issued) / 86400:.1f} days ago."
            raise NotAuthenticated(
                "refresh failed -- the 7-day refresh token has likely expired."
                f"{age} Re-run `python -m gexdash.providers.schwab login`. "
                f"[{resp.status_code}] {resp.text[:200]}"
            )
        new = resp.json()
        # Schwab does not always echo the refresh token back.
        new.setdefault("refresh_token", token["refresh_token"])
        self._save(new)
        return new

    def access_token(self) -> str:
        """A bearer token for the next request, refreshed first if lapsed.

        Raises :class:`NotAuthenticated`, without a network call, when the
        credentials are unset, no token is stored, or the refresh token's
        7 days are already up.
        """
        if not self.configured:
            raise NotAuthenticated(
                "SCHWAB_APP_KEY / SCHWAB_APP_SECRET are not set. If they are in a .env, "
                "check that gexdash.config.load_dotenv() ran before the provider was built."
            )
        token = self._load()
        if not token:
            raise NotAuthenticated("not logged in; run `python -m gexdash.providers.schwab login`")

        # Check the 7-day clock before spending a round trip on a refresh
        # that cannot succeed.
        refresh_expires = token.get("refresh_expires_at")
        if refresh_expires and time.time() >= refresh_expires:
            raise NotAuthenticated(
                "the 7-day refresh token has expired -- Schwab requires a new browser "
                "consent. Run `python -m gexdash.providers.schwab login`."
            )

        if time.time() >= token.get("expires_at", 0):
            token = self._refresh_once(lambda t: time.time() >= t.get("expires_at", 0))
        return token["access_token"]

    def refresh_rejected(self, rejected: str) -> str:
        """A new access token after Schwab answered 401 to ``rejected``.

        Refreshed once however many threads were turned away with the same
        token: the ones that waited get the token the first one fetched.
        """
        return self._refresh_once(lambda t: t.get("access_token") == rejected)["access_token"]

    def _refresh_once(self, still_needed) -> dict:
        """Refresh under the lock if ``still_needed(token)`` is still true
        once it is held, and return the token.

        A refresh that failed in the last :data:`REFRESH_FAILURE_HOLD`
        seconds, with the same refresh token, fails again without a request.
        """
        with self._refresh_lock:
            token = self._load()
            if not token:
                raise NotAuthenticated("not logged in; run `python -m gexdash.providers.schwab login`")
            if not still_needed(token):
                return token                 # another thread refreshed while this one waited
            failed = self._refresh_failed
            if (failed is not None and failed[1] == token.get("refresh_token")
                    and time.monotonic() - failed[0] < self.REFRESH_FAILURE_HOLD):
                raise type(failed[2])(str(failed[2]))
            try:
                return self.refresh()
            except ProviderError as exc:
                self._refresh_failed = (time.monotonic(), token.get("refresh_token"), exc)
                raise


class SchwabProvider:
    """Chains, quotes, price history and breadth from the Schwab Trader API.

    Credentials come from ``auth`` (by default read from the environment).
    One ``httpx`` client per instance, so connections are reused. Spot and
    price-history prices are checked against the instrument's
    ``plausible_spot`` band before use, the guard against a root resolving
    to a different security.
    """

    name = "schwab"

    def __init__(self, auth: SchwabAuth | None = None, timeout: float = 30.0) -> None:
        self.auth = auth or SchwabAuth()
        self._client = httpx.Client(timeout=timeout)

    def _get(self, path: str, params: dict) -> dict:
        """GET a market-data path with the bearer token, as parsed JSON.

        A 401 refreshes the token (once across threads, see
        :meth:`SchwabAuth.refresh_rejected`) and retries once. Any other
        non-200, a network error or a body that is not JSON raises
        :class:`ProviderError`; a login problem raises
        :class:`NotAuthenticated`, a subclass of it.
        """
        try:
            token = self.auth.access_token()
            resp = self._client.get(
                f"{BASE_URL}{path}", params=params, headers={"Authorization": f"Bearer {token}"},
            )
            if resp.status_code == 401:
                token = self.auth.refresh_rejected(token)
                resp = self._client.get(
                    f"{BASE_URL}{path}", params=params, headers={"Authorization": f"Bearer {token}"},
                )
        except httpx.HTTPError as exc:
            # A timeout or a dropped connection is a provider failure like any
            # other: callers catch ProviderError, and an httpx error escaping
            # them failed whole requests with a 500.
            raise ProviderError(f"GET {path} failed: {type(exc).__name__}: {exc}") from exc
        if resp.status_code != 200:
            raise ProviderError(f"GET {path} failed [{resp.status_code}]: {resp.text[:400]}")
        try:
            return resp.json()
        except ValueError as exc:
            raise ProviderError(f"GET {path} returned something that is not JSON: {resp.text[:200]!r}") from exc

    # ------------------------------------------------------------------

    def get_spot(self, instrument: Instrument) -> float:
        """The latest trade (:func:`_newest_trade`), else the quote's
        ``lastPrice``, ``mark`` or ``closePrice``.

        So from 20:00 to 04:00 ET, spot -- and the exposure re-priced at it
        -- follows the overnight session's trades, not the 19:59 print.

        Raises :class:`ProviderError` when no quote or no usable price comes
        back, or when the price falls outside the instrument's plausible band.
        """
        data = self._get("/quotes", {"symbols": instrument.quote_symbol})
        node = _quote_node(data, instrument.quote_symbol)
        if not node:
            raise ProviderError(f"no quote returned for {instrument.quote_symbol}")
        newest = _newest_trade(node)
        if newest:
            self._assert_plausible(instrument, newest[0], "quote")
            return newest[0]
        quote = node.get("quote", {})
        for field in ("lastPrice", "mark", "closePrice"):
            value = _clean(quote.get(field))
            if value:
                self._assert_plausible(instrument, value, "quote")
                return value
        raise ProviderError(f"no usable price in quote for {instrument.quote_symbol}: {quote}")

    def get_last_trade(self, instrument: Instrument) -> tuple[float, int] | None:
        """The latest trade Schwab quotes, as (price, epoch milliseconds).

        See :func:`_newest_trade`. None when there is no trade; raises
        :class:`ProviderError` like :meth:`get_spot`.
        """
        data = self._get("/quotes", {"symbols": instrument.quote_symbol})
        node = _quote_node(data, instrument.quote_symbol)
        if not node:
            return None
        best = _newest_trade(node)
        if best:
            self._assert_plausible(instrument, best[0], "last trade")
        return best

    def get_book(self, instrument: Instrument, *, now_ms: int | None = None) -> dict | None:
        """The best bid and ask with their sizes (:func:`_newest_book`), the
        time they were quoted (epoch ms, ``at_ms``) and whether the market is
        open for them (``state``, :func:`book_state`). None when Schwab
        quotes no bid or ask for the symbol. Raises :class:`ProviderError`
        like :meth:`get_spot`.
        """
        data = self._get("/quotes", {"symbols": instrument.quote_symbol})
        node = _quote_node(data, instrument.quote_symbol)
        book = _newest_book(node) if node else None
        if book is None:
            return None
        now_ms = int(time.time() * 1000) if now_ms is None else now_ms
        future = instrument.is_future or node.get("assetMainType") == "FUTURE"
        status = str((node.get("quote") or {}).get("securityStatus") or "")
        sessions = None if future else self._equity_hours(now_ms)
        return {**book, "state": book_state(book, status=status, future=future, sessions=sessions,
                                            now_ms=now_ms)}

    def _equity_hours(self, now_ms: int) -> list[tuple[int, int]] | None:
        """Today's equity sessions (:func:`_equity_sessions`), read once a
        day; None while they cannot be read, retried every few minutes."""
        day = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).astimezone(EXCHANGE_TZ).date()
        cache = self.__dict__.setdefault("_hours_cache", {})
        hit = cache.get(day)
        if hit is not None and (hit[1] is not None or time.monotonic() - hit[0] < _HOURS_RETRY_SECONDS):
            return hit[1]
        try:
            sessions = _equity_sessions(self._get("/markets", {"markets": "equity", "date": day.isoformat()}))
        except ProviderError as exc:
            log.debug("Equity market hours for %s unavailable: %s", day, exc)
            sessions = None
        cache.clear()
        cache[day] = (time.monotonic(), sessions)
        return sessions

    def get_quotes(self, symbols: list[str]) -> dict[str, dict]:
        """Last, open, high and low for a batch of symbols in one /quotes call.

        Keyed as asked, a futures root included (Schwab answers ``/ES`` as
        ``/ESH27``; see :func:`_quote_node`). A symbol Schwab does not carry,
        or one with no usable last price, is left out rather than raised:
        callers fall back per symbol. ``time`` is the last trade's time (UTC,
        ISO), else the quote's. Note Schwab's ``closePrice`` is not returned:
        after the session it is that day's close, not the previous one.

        Checked on 2026-11-28: the VIX family (``$VIX``, ``$VIX1D``,
        ``$VIX9D``, ``$VIX3M``, ``$VIX6M``, ``$VIX1Y``, ``$VIXMO``) resolves.
        CFE's VX futures do not, in any spelling.
        """
        data = self._get("/quotes", {"symbols": ",".join(symbols)})
        out: dict[str, dict] = {}
        for symbol in symbols:
            node = _quote_node(data, symbol)
            if node is None:
                continue
            quote = node.get("quote", {})
            last = _clean(quote.get("lastPrice")) or _clean(quote.get("mark"))
            if not last:
                continue
            stamp = quote.get("tradeTime") or quote.get("quoteTime")
            out[symbol] = {
                "last": last,
                "open": _clean(quote.get("openPrice")) or None,
                "high": _clean(quote.get("highPrice")) or None,
                "low": _clean(quote.get("lowPrice")) or None,
                "time": (datetime.fromtimestamp(stamp / 1000, tz=timezone.utc).isoformat()
                         if isinstance(stamp, (int, float)) and stamp > 0 else None),
            }
        return out

    def get_chain(self, instrument: Instrument, *, max_dte: float | None = None) -> OptionChain:
        """Every contract expiring from today (exchange date) to ``max_dte``
        days out, or 400 days when None.

        ``max_dte`` is applied by expiry date here; ``exposure.compute``
        applies the exact window later. Oversized responses are split by date
        and merged (:meth:`_fetch_chain_span`) rather than truncated by
        strike. Spot is the chain's own underlying price, checked against the
        plausible band, and OI is dated to the previous session.

        Futures are refused: Schwab answers ``/ES`` and ``/NQ``, and their
        dated contracts, with a 400 (checked 2026-12-20), though their quotes
        and price history work. That 400 is reported as such rather than as
        Schwab's bare "Check Param Values".
        """
        today = exchange_today()
        span_days = int(max_dte) + 1 if max_dte is not None else 400
        try:
            data = self._fetch_chain_span(
                instrument, today, date.fromordinal(today.toordinal() + span_days)
            )
        except ProviderError as exc:
            if instrument.is_future and "[400]" in str(exc):
                raise ProviderError(_FUTURES_CHAIN_REFUSED.format(symbol=instrument.chain_symbol)) from exc
            raise
        if data.get("status") == "FAILED":
            raise ProviderError(f"chain request failed for {instrument.chain_symbol}: {data}")

        spot = _clean(data.get("underlyingPrice"))
        if spot is None:
            underlying = data.get("underlying") or {}
            spot = _clean(underlying.get("last")) or _clean(underlying.get("mark"))
        if spot is None:
            raise ProviderError("chain response carried no underlying price")
        self._assert_plausible(instrument, spot, "chain")

        rows = list(self._iter_contracts(data.get("callExpDateMap", {}), "C"))
        rows += list(self._iter_contracts(data.get("putExpDateMap", {}), "P"))
        if not rows:
            raise ProviderError("chain response contained no contracts")

        return build_chain(
            instrument,
            spot,
            rows,
            asof=datetime.now(timezone.utc),
            # Schwab surfaces the OCC field, which is a prior-session figure.
            oi_asof=self._infer_oi_date(),
            meta={"provider": "schwab", "symbol": instrument.chain_symbol},
        )

    def get_breadth(self, exchange: str) -> BreadthSnapshot:
        """Exchange breadth from the thinkorswim internals symbols.

        One batched /quotes call for the whole panel, rather than 500
        per-constituent quotes. Each metric resolves independently: a ticker
        that this entitlement does not carry degrades that one field and is
        reported by name, since the exact symbols vary.
        """
        try:
            table = BREADTH_SYMBOLS[exchange]
        except KeyError:
            raise BreadthUnavailable(f"no breadth symbols defined for {exchange!r}") from None

        try:
            data = self._get("/quotes", {"symbols": ",".join(table.values())})
        except ProviderError as exc:
            raise BreadthUnavailable(str(exc)) from None

        invalid = set(data.get("errors", {}).get("invalidSymbols", []) or [])

        values: dict[str, float | None] = {}
        unresolved: dict[str, str] = {}
        for metric, symbol in table.items():
            node = data.get(symbol)
            value = None
            if node and symbol not in invalid:
                quote = node.get("quote", node)
                for fld in ("lastPrice", "mark", "closePrice", "netChange"):
                    value = _clean(quote.get(fld))
                    if value is not None:
                        break

            # An exchange series sitting at exactly 0.0 is not populated on
            # this entitlement. Observed live: every Nasdaq internal returns
            # 0.0, and $ADD returns 0.0 while $ADVN/$DECN carry real counts.
            # Treating those zeros as data would render "0 advancing issues"
            # and a net that contradicts the counts beside it.
            if value == 0.0 and metric in _ZERO_MEANS_MISSING:
                value = None

            if value is None:
                unresolved[metric] = symbol
            values[metric] = value

        if not values.get("advancing") and not values.get("declining"):
            raise BreadthUnavailable(
                f"{exchange} advance/decline is not populated on this entitlement "
                f"({table['advancing']}, {table['declining']} returned "
                f"{'invalid symbol' if table['advancing'] in invalid else 'no value'}). "
                "Schwab carries the NYSE series; the Nasdaq equivalents resolve but "
                "return zeros. See BREADTH_SYMBOLS in gexdash/breadth.py."
            )

        if unresolved:
            log.warning("%s breadth: unresolved symbols %s", exchange, unresolved)

        return build_snapshot(exchange, values, unresolved=unresolved)

    def get_price_history(
        self,
        instrument: Instrument,
        *,
        interval_minutes: int = 1,
        lookback_hours: float = 7.0,
        plan=None,
    ) -> PriceBars:
        """Candles from /marketdata/v1/pricehistory.

        With a :class:`~gexdash.history.Plan` the range/interval vocabulary
        drives the request; without one it falls back to the original
        minutes-and-hours form so existing callers keep working.
        """
        # Futures roots (/ES, /NQ) are continuous-contract aliases that
        # Schwab's documentation does not cover. They are *requested* rather
        # than refused up front, and the response decides: a feed error or an
        # empty series is reported with the feed's own reason, and a series
        # whose last price is outside the instrument's plausible band is
        # refused below -- that is the tripwire for a root resolving to a
        # different security (bare ES is Eversource Energy). What passes is
        # served with an explicit "unverified" note, never silently.
        if plan is not None:
            params = {
                "symbol": instrument.quote_symbol,
                **plan.request_params(),
                "needExtendedHoursData": (
                    "true" if plan.frequency_type == "minute" and plan.extended_hours else "false"
                ),
            }
            served_minutes = plan.frequency if plan.frequency_type == "minute" else 0
        else:
            freq = min((1, 5, 10, 15, 30), key=lambda f: abs(f - interval_minutes))
            params = {
                "symbol": instrument.quote_symbol,
                "periodType": "day", "period": 1,
                "frequencyType": "minute", "frequency": freq,
                "needExtendedHoursData": "true",
            }
            served_minutes = freq

        try:
            data = self._get("/pricehistory", params)
        except NotAuthenticated:
            raise                       # callers stop asking: no other symbol will load either
        except ProviderError as exc:
            raise PriceHistoryUnavailable(str(exc)) from None

        if data.get("empty") or not data.get("candles"):
            raise PriceHistoryUnavailable(
                f"no candles returned for {instrument.quote_symbol} "
                f"({params['periodType']}/{params['period']} "
                f"{params['frequencyType']}/{params['frequency']})"
            )

        candles = data["candles"]
        if plan is None:
            wanted = int(lookback_hours * 60 / max(served_minutes, 1))
            candles = candles[-wanted:] if wanted > 0 else candles

        bars = build_bars(
            instrument,
            [
                {"time": c["datetime"], "open": c["open"], "high": c["high"],
                 "low": c["low"], "close": c["close"], "volume": c.get("volume", 0)}
                for c in candles
            ],
            interval_minutes=served_minutes or 1440,
            meta={"provider": "schwab", "symbol": instrument.quote_symbol,
                  "provider_request": params},
        )

        lo, hi = instrument.plausible_spot
        if not (lo <= bars.last <= hi):
            raise PriceHistoryUnavailable(
                f"{instrument.quote_symbol} price history ends at {bars.last:,.2f}, outside the "
                f"plausible band {lo:,.0f}-{hi:,.0f} for {instrument.label}; the symbol has "
                "almost certainly resolved to a different security."
            )
        if instrument.is_future:
            # Observed live (2026-11-23, /ES and /NQ): an unadjusted front-month
            # series that rolls on the Monday of expiry week, leaving a step
            # of roughly 0.5-1.5% (the calendar spread) at each roll. Whether
            # that step is removed is the caller's choice (futures.back_adjust).
            bars.meta["unverified"] = (
                f"{instrument.quote_symbol} history is a continuous-contract alias Schwab does not "
                "document; served because its last price passed the plausibility check."
            )

        if plan is not None and plan.aggregate_minutes:
            from ..history import aggregate
            bars = aggregate(bars, plan.aggregate_minutes)
        return bars

    #: Recursion cap for the date-bisection below. 2^6 = 64 slices is far
    #: more than any 60-day window needs; a deeper split means something
    #: other than response size is failing.
    _MAX_CHAIN_SPLITS = 6

    def _fetch_chain_span(self, instrument: Instrument, start: date, end: date, depth: int = 0) -> dict:
        """Fetch a chain over a date span, bisecting if the response is too big.

        Schwab's gateway rejects oversized responses with a 502
        ``protocol.http.TooBigBody``. A full SPX or NDX chain across a 60-day
        window comfortably exceeds it -- thousands of strikes times a dozen
        expiries -- while SPY and QQQ fit.

        The obvious fix is ``strikeCount``, but that silently truncates the
        wings, and the wings are where put walls live: the aggregate would
        come back smaller with nothing to say it had. Splitting by date and
        merging returns the *complete* chain, at the cost of a few extra
        requests on the two big index symbols.
        """
        params = {
            "symbol": instrument.chain_symbol,
            "contractType": "ALL",
            "includeUnderlyingQuote": "true",
            "strategy": "SINGLE",
            "fromDate": start.isoformat(),
            "toDate": end.isoformat(),
        }
        try:
            return self._get("/chains", params)
        except ProviderError as exc:
            too_big = "TooBigBody" in str(exc) or "Body buffer overflow" in str(exc)
            if not too_big or depth >= self._MAX_CHAIN_SPLITS or (end - start).days < 1:
                raise

        mid_ord = start.toordinal() + max((end.toordinal() - start.toordinal()) // 2, 1)
        mid = date.fromordinal(mid_ord)
        log.info("%s chain too large for %s..%s; splitting at %s", instrument.key, start, end, mid)
        left = self._fetch_chain_span(instrument, start, mid, depth + 1)
        right = self._fetch_chain_span(instrument, date.fromordinal(mid_ord + 1), end, depth + 1)
        return self._merge_chain_responses(left, right)

    @staticmethod
    def _merge_chain_responses(left: dict, right: dict) -> dict:
        """Combine two chain payloads.

        The expiry maps are keyed ``"YYYY-MM-DD:DTE"``, and the date slices do
        not overlap, so a shallow merge per side is enough. Strike maps within
        a shared expiry key are merged too, in case a boundary lands mid-expiry.
        """
        merged = dict(left)
        for side in ("callExpDateMap", "putExpDateMap"):
            combined = dict(left.get(side) or {})
            for exp_key, strikes in (right.get(side) or {}).items():
                if exp_key in combined:
                    combined[exp_key] = {**combined[exp_key], **strikes}
                else:
                    combined[exp_key] = strikes
            merged[side] = combined

        # Prefer whichever slice actually carried an underlying price.
        if not _clean(merged.get("underlyingPrice")):
            merged["underlyingPrice"] = right.get("underlyingPrice")
        if not merged.get("underlying"):
            merged["underlying"] = right.get("underlying")
        return merged

    @staticmethod
    def _iter_contracts(exp_map: dict, right: str):
        """Flatten one ``{expiry: {strike: [contract]}}`` map into
        :func:`build_chain` rows.

        IV arrives in percent and is converted to a decimal. A missing IV
        becomes 0.0: the contract is kept, its OI and volume still count, but
        it carries next to no gamma. Sentinels are cleaned, and a contract
        with no expiration date is skipped.
        """
        for _exp_key, strikes in exp_map.items():
            for _strike_key, contracts in strikes.items():
                for c in contracts:
                    iv_pct = _clean(c.get("volatility"))
                    expiry_raw = c.get("expirationDate")
                    if not expiry_raw:
                        continue
                    yield {
                        "strike": float(c["strikePrice"]),
                        # e.g. "2026-08-10T20:00:00.000+00:00"
                        "expiry": datetime.fromisoformat(expiry_raw.replace("Z", "+00:00")).replace(tzinfo=None),
                        "right": right,
                        # Schwab quotes volatility in percent.
                        "iv": (iv_pct / 100.0) if iv_pct is not None else 0.0,
                        "open_interest": _clean(c.get("openInterest"), 0.0) or 0.0,
                        "volume": _clean(c.get("totalVolume"), 0.0) or 0.0,
                        # Kept purely so tests/test_crosscheck.py can diff our
                        # greeks against Schwab's and catch a bad rate or
                        # dividend assumption before it corrupts VANX/CEX.
                        "delta": _clean(c.get("delta")),
                        "gamma": _clean(c.get("gamma")),
                    }

    @staticmethod
    def _assert_plausible(instrument: Instrument, spot: float, what: str) -> None:
        """Refuse a price that cannot belong to this instrument.

        A root that resolves to the wrong security is the worst failure this
        client can have, because nothing downstream would notice: the greeks,
        the multiplier and the whole exposure surface would be computed
        correctly for an instrument nobody asked about.
        """
        lo, hi = instrument.plausible_spot
        if not (lo <= spot <= hi):
            raise ProviderError(
                f"{instrument.key} {what} returned {spot:,.2f}, outside the plausible band "
                f"{lo:,.0f}-{hi:,.0f}. The symbol {instrument.chain_symbol!r} has almost "
                f"certainly resolved to a different security -- Schwab's bare 'ES', for "
                f"instance, is Eversource Energy."
            )

    @staticmethod
    def _infer_oi_date() -> date:
        """OCC publishes OI before the open for the prior session."""
        return previous_session()


def _extract_code(text: str) -> str:
    """Pull the auth code out of a pasted redirect URL, or accept a bare code.

    Schwab's ``code`` is URL-encoded and ends in ``@`` once decoded, which
    trips people up when they hand-edit it -- so take the whole URL wherever
    possible and let urllib do the decoding.
    """
    text = text.strip().strip("'\"")
    if not text:
        return ""

    parsed = urlparse(text)
    if parsed.scheme or parsed.query or "?" in text:
        # It is a URL. If it carries no ?code= there is nothing to extract --
        # returning the whole URL as if it were the code would send the
        # entire address to the token endpoint and produce a baffling
        # invalid_grant.
        return parse_qs(parsed.query).get("code", [""])[0]

    return text                      # a bare code, pasted on its own


def _login_cli(argv: list[str]) -> int:
    """Exchange an authorization code for tokens.

    Works three ways, because ``input()`` raises EOFError the moment stdin is
    not a terminal -- which is every non-interactive shell, CI job and
    container:

        python -m gexdash.providers.schwab login '<redirect url>'
        echo '<redirect url>' | python -m gexdash.providers.schwab login
        python -m gexdash.providers.schwab login          # interactive prompt
    """
    auth = SchwabAuth()
    if not auth.configured:
        print("SCHWAB_APP_KEY / SCHWAB_APP_SECRET are not set.", file=sys.stderr)
        print("Check your .env sits at the repo root; `status` shows what resolved.", file=sys.stderr)
        return 1

    raw = argv[0] if argv else ""

    if not raw and not sys.stdin.isatty():
        raw = sys.stdin.read()               # piped

    if not raw and sys.stdin.isatty():
        print("\n1. Opening Schwab authorization in your browser:")
        print(f"   {auth.authorize_url()}\n")
        try:
            webbrowser.open(auth.authorize_url())
        except Exception:
            pass
        print("2. Log in and approve.")
        print("3. The browser will fail to load the callback -- that is expected.")
        print("   Copy the FULL url from the address bar and paste it below.\n")
        raw = input("Redirect URL: ")

    code = _extract_code(raw)
    if not code:
        print("\nNo authorization code supplied. Two steps:\n", file=sys.stderr)
        print("  1. Open this and approve:\n", file=sys.stderr)
        print(f"     {auth.authorize_url()}\n", file=sys.stderr)
        print("  2. Copy the full URL the browser lands on and run:\n", file=sys.stderr)
        print("     python -m gexdash.providers.schwab login '<paste it here>'\n", file=sys.stderr)
        print("  The code is single-use and expires within minutes. Piping it via", file=sys.stderr)
        print("  stdin keeps it out of shell history:", file=sys.stderr)
        print("     pbpaste | python -m gexdash.providers.schwab login\n", file=sys.stderr)
        return 2

    candidates = auth.redirect_candidates()
    errors: list[tuple[str, str]] = []
    accepted = None
    for candidate in candidates:
        try:
            auth.exchange_code_value(code, redirect_uri=candidate)
            accepted = candidate
            break
        except ProviderError as exc:
            errors.append((candidate, str(exc)[:180]))

    if accepted is None:
        print("\nToken exchange failed for every redirect_uri form tried:\n", file=sys.stderr)
        for candidate, err in errors:
            print(f"  {candidate!r}\n      {err}\n", file=sys.stderr)
        print("Credentials are not the problem if `status` showed Basic auth accepted.", file=sys.stderr)
        print("Remaining causes, in order:", file=sys.stderr)
        print("  1. The app is not 'Ready For Use' on developer.schwab.com. An app still", file=sys.stderr)
        print("     'Approved - Pending' authorizes fine but cannot exchange codes.", file=sys.stderr)
        print("  2. The code was already used -- each one works exactly once.", file=sys.stderr)
        print("  3. The registered callback differs from all of the above forms.", file=sys.stderr)
        return 1

    if accepted != auth.callback_url:
        print(f"\nNOTE: the configured callback {auth.callback_url!r} was rejected;", flush=True)
        print(f"      {accepted!r} was accepted. Update SCHWAB_CALLBACK_URL in .env to match.", flush=True)

    st = auth.status()
    print(f"\nSaved token to {auth.token_path}")
    print(f"Access token valid for {st['access_expires_in_minutes']:.0f} minutes (auto-refreshed).")
    print(f"Refresh token valid for {st['refresh_expires_in_days']:.1f} days -- then browser consent again.")
    return 0


def _autologin_cli(argv: list[str]) -> int:
    """Browser -> local HTTPS listener -> token, with no copy-paste.

    Exchanges the code inside the redirect handler, so it is spent
    milliseconds after Schwab issues it rather than after a human round-trip.
    """
    from ..oauth_loopback import can_bind, capture_code, port_for

    # Checked first: the listener's certificate needs it, and finding out after
    # the browser has opened would waste a single-use authorization code.
    if importlib.util.find_spec("cryptography") is None:
        print("autologin needs the optional 'cryptography' package:", file=sys.stderr)
        print("    pip install -e '.[autologin]'", file=sys.stderr)
        print("Or connect without it: open /connect in the dashboard, or run `login`.", file=sys.stderr)
        return 1

    auth = SchwabAuth()
    if not auth.configured:
        print("SCHWAB_APP_KEY / SCHWAB_APP_SECRET are not set.", file=sys.stderr)
        return 1

    port = int(argv[argv.index("--port") + 1]) if "--port" in argv else port_for(auth.callback_url)

    ok, why = can_bind(port)
    if not ok:
        print(f"\nCannot listen on 127.0.0.1:{port} -- {why}\n", file=sys.stderr)
        print("Two ways forward:\n", file=sys.stderr)
        print("  a) Run this one command with sudo (only the listener needs the port):", file=sys.stderr)
        print("       sudo -E python -m gexdash.providers.schwab autologin\n", file=sys.stderr)
        print("  b) Change the callback on developer.schwab.com to a high port, e.g.", file=sys.stderr)
        print("       https://127.0.0.1:8182/", file=sys.stderr)
        print("     set the same value in .env, and re-run without sudo. No root at all.", file=sys.stderr)
        print("\n  Or keep using the paste flow:  pbpaste | ... login", file=sys.stderr)
        return 2

    exchanged: dict = {}

    def _exchange(code: str):
        # Runs inside the redirect handler. Try each redirect_uri form,
        # because Schwab's authorize endpoint tolerates a trailing-slash
        # difference that its token endpoint rejects.
        errors = []
        for candidate in auth.redirect_candidates():
            try:
                auth.exchange_code_value(code, redirect_uri=candidate)
                exchanged["redirect_uri"] = candidate
                return None
            except ProviderError as exc:
                errors.append(f"{candidate}: {str(exc)[:150]}")
        return " | ".join(errors)

    print(f"\nListening on https://127.0.0.1:{port}/  (self-signed certificate)")
    print("Your browser will warn about the certificate -- that is expected on a")
    print("loopback listener. Choose Advanced -> Proceed so the redirect can land.\n")
    print("Opening Schwab authorization...")

    outcome = capture_code(auth.authorize_url(), port, on_code=_exchange)

    if outcome["error"]:
        print(f"\nFailed: {outcome['error']}", file=sys.stderr)
        return 1
    if outcome["exchange_error"]:
        print(f"\nGot the code, but the exchange failed:\n  {outcome['exchange_error']}\n", file=sys.stderr)
        print("Credentials are fine if `status` showed Basic auth accepted, so the", file=sys.stderr)
        print("remaining cause is app state: the app must be 'Ready For Use' on", file=sys.stderr)
        print("developer.schwab.com. 'Approved - Pending' authorizes but cannot", file=sys.stderr)
        print("exchange codes.", file=sys.stderr)
        return 1

    used = exchanged.get("redirect_uri")
    if used and used != auth.callback_url:
        print(f"\nNOTE: {auth.callback_url!r} was rejected; {used!r} worked.")
        print("      Update SCHWAB_CALLBACK_URL in .env to match.")

    st = auth.status()
    print(f"\nSaved token to {auth.token_path}")
    print(f"Access token valid {st['access_expires_in_minutes']:.0f} min (auto-refreshed).")
    print(f"Refresh token valid {st['refresh_expires_in_days']:.1f} days, then consent again.")
    return 0


def _status_cli() -> int:
    """The ``status`` command: resolved settings, both token clocks, and one
    live $SPX quote. Exits 1 if not authenticated or the live call fails."""
    from ..config import settings_report

    print("Settings")
    for key, value, source in settings_report():
        print(f"  {key:28} {value:26} {source}")

    auth = SchwabAuth()
    print("\nAuthentication")
    st = auth.status()
    for k, v in st.items():
        print(f"  {k:28} {v}")

    if not st.get("authenticated"):
        return 1

    # An unexpired token still proves nothing until a call succeeds.
    print("\nLive check")
    try:
        provider = SchwabProvider(auth)
        spot = provider.get_spot(_instruments.SPX)
        print(f"  $SPX spot                    {spot}")
    except Exception as exc:
        print(f"  FAILED: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    rest = sys.argv[2:]
    if cmd == "login":
        raise SystemExit(_login_cli(rest))
    if cmd == "status":
        raise SystemExit(_status_cli())
    if cmd == "autologin":
        raise SystemExit(_autologin_cli(rest))
    if cmd == "authurl":
        print(SchwabAuth().authorize_url())
        raise SystemExit(0)
    print(__doc__)
    print("Commands:\n"
          "  autologin [--port N]    browser -> local listener -> token (no paste)\n"
          "  authurl                 print the authorization URL\n"
          "  login '<redirect url>'  exchange the code (also accepts stdin)\n"
          "  status                  settings, both token clocks, live check")
