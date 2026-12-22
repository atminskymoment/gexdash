"""Schwab login handling under load: one refresh however many requests find
the token lapsed or refused, a failed refresh not repeated by every waiting
request, and network failures reported as provider errors. No network: the
token endpoint and the market-data API are stand-ins."""

from __future__ import annotations

import json
import threading
import time

import httpx
import pytest

from gexdash import instruments
from gexdash.technicals import plan_for
from gexdash.providers import schwab
from gexdash.providers.base import NotAuthenticated, ProviderError
from gexdash.providers.schwab import SchwabAuth, SchwabProvider

THREADS = 8


def auth_with(tmp_path, *, expired: bool = False) -> SchwabAuth:
    now = time.time()
    path = tmp_path / "schwab_token.json"
    path.write_text(json.dumps({
        "access_token": "old", "refresh_token": "r1",
        "expires_at": now - 5 if expired else now + 1500,
        "refresh_issued_at": now - 86400, "refresh_expires_at": now + 6 * 86400,
    }))
    return SchwabAuth(app_key="key", app_secret="secret", token_path=path)


class TokenEndpoint:
    """Stands in for ``httpx.post`` to Schwab's token URL; counts the calls."""

    def __init__(self, status: int = 200, delay: float = 0.05) -> None:
        self.status, self.delay, self.calls = status, delay, 0
        self.lock = threading.Lock()

    def __call__(self, url, **kw):
        with self.lock:
            self.calls += 1
        time.sleep(self.delay)        # long enough for the other threads to queue up behind it
        if self.status != 200:
            return httpx.Response(self.status, text='{"error":"invalid_client"}')
        return httpx.Response(200, json={"access_token": "new", "refresh_token": "r1", "expires_in": 1800})


def run_together(fn, n: int = THREADS) -> list:
    """``fn()`` on ``n`` threads at once; each result or exception, in order."""
    out: list = [None] * n

    def one(i):
        try:
            out[i] = fn()
        except Exception as exc:
            out[i] = exc

    threads = [threading.Thread(target=one, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    return out


# ----------------------------------------------------------------------
# A refused access token: refreshed once across threads
# ----------------------------------------------------------------------


def test_requests_refused_together_refresh_the_token_once(tmp_path, monkeypatch):
    endpoint = TokenEndpoint()
    monkeypatch.setattr(schwab.httpx, "post", endpoint)
    turned_away = threading.Barrier(THREADS, timeout=5)

    def api(request):
        if request.headers["Authorization"] == "Bearer old":
            turned_away.wait()        # every thread is refused before any refreshes
            return httpx.Response(401, text="expired")
        return httpx.Response(200, json={"ok": True})

    p = SchwabProvider(auth_with(tmp_path))
    p._client = httpx.Client(transport=httpx.MockTransport(api))
    got = run_together(lambda: p._get("/quotes", {}))
    assert got == [{"ok": True}] * THREADS
    assert endpoint.calls == 1


def test_a_lapsed_token_is_refreshed_once_by_requests_that_find_it_together(tmp_path, monkeypatch):
    endpoint = TokenEndpoint()
    monkeypatch.setattr(schwab.httpx, "post", endpoint)
    auth = auth_with(tmp_path, expired=True)
    assert run_together(auth.access_token) == ["new"] * THREADS
    assert endpoint.calls == 1


# ----------------------------------------------------------------------
# A failed refresh: not repeated by every waiting request
# ----------------------------------------------------------------------


def test_a_refused_refresh_is_asked_once_and_every_waiting_request_gets_its_error(tmp_path, monkeypatch):
    endpoint = TokenEndpoint(status=400)
    monkeypatch.setattr(schwab.httpx, "post", endpoint)
    auth = auth_with(tmp_path, expired=True)
    got = run_together(auth.access_token)
    assert all(isinstance(e, NotAuthenticated) and "refresh failed" in str(e) for e in got)
    assert endpoint.calls == 1


def test_a_refused_refresh_is_asked_again_after_the_hold_or_a_new_login(tmp_path, monkeypatch):
    endpoint = TokenEndpoint(status=400, delay=0)
    monkeypatch.setattr(schwab.httpx, "post", endpoint)
    auth = auth_with(tmp_path, expired=True)
    for _ in range(3):
        with pytest.raises(NotAuthenticated):
            auth.access_token()
    assert endpoint.calls == 1

    monkeypatch.setattr(SchwabAuth, "REFRESH_FAILURE_HOLD", 0.0)
    with pytest.raises(NotAuthenticated):
        auth.access_token()
    assert endpoint.calls == 2

    monkeypatch.setattr(SchwabAuth, "REFRESH_FAILURE_HOLD", 60.0)
    auth._save({"access_token": "fresh", "refresh_token": "r2", "expires_in": 0}, new_consent=True)
    with pytest.raises(NotAuthenticated):
        auth.access_token()           # a new refresh token is tried, not refused from memory
    assert endpoint.calls == 3


def test_an_unreachable_token_endpoint_is_a_provider_error(tmp_path, monkeypatch):
    def down(url, **kw):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(schwab.httpx, "post", down)
    with pytest.raises(ProviderError, match="token refresh failed: ConnectError"):
        auth_with(tmp_path, expired=True).access_token()


# ----------------------------------------------------------------------
# The market-data API failing
# ----------------------------------------------------------------------


@pytest.mark.parametrize("failure", [httpx.ConnectError("refused"), httpx.ReadTimeout("slow")])
def test_a_network_failure_is_a_provider_error(tmp_path, failure):
    def api(request):
        raise failure

    p = SchwabProvider(auth_with(tmp_path))
    p._client = httpx.Client(transport=httpx.MockTransport(api))
    with pytest.raises(ProviderError, match=f"GET /quotes failed: {type(failure).__name__}"):
        p._get("/quotes", {})


def test_a_body_that_is_not_json_is_a_provider_error(tmp_path):
    p = SchwabProvider(auth_with(tmp_path))
    p._client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<html>")))
    with pytest.raises(ProviderError, match="not JSON"):
        p._get("/quotes", {})


def test_a_login_failure_is_not_reported_as_missing_price_history(tmp_path):
    """The scan stops at the first ``NotAuthenticated``; reported as
    ``PriceHistoryUnavailable`` it would look like one stock's gap."""
    p = SchwabProvider(SchwabAuth(app_key="key", app_secret="secret", token_path=tmp_path / "none.json"))
    plan, _ = plan_for("5D", "5m", session="eth")
    with pytest.raises(NotAuthenticated):
        p.get_price_history(instruments.get("SPY"), plan=plan)
