"""The Gamma History view: CSV import, the recorded series, its endpoints
(gamma.py) and the pure helpers in static/gammahist.js."""

from __future__ import annotations

import shutil
import subprocess
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from gexdash import exposure, gamma
from gexdash.instruments import resolve
from gexdash.providers.base import ProviderError
from gexdash.providers.mock import MockProvider
from gexdash.server import app, set_provider
from gexdash.store import CachedProvider, ChainStore

STATIC = Path(__file__).resolve().parents[1] / "gexdash" / "static"
NODE = shutil.which("node")
DIX = "date,price,dix,gex\n2026-12-16,6974.08,0.41,-89168669.1\n2026-12-15,6893.46,0.42,-1169372756.17\n"


def _chain(symbol: str, asof: datetime):
    chain = MockProvider().get_chain(resolve(symbol), max_dte=60)
    chain.asof = asof
    return chain


def _utc(*a) -> datetime:
    return datetime(*a, tzinfo=timezone.utc)


# ------------------------------------------------------------------ import


def test_parse_sorts_names_the_vendor_and_keeps_prices():
    p = gamma.parse_csv(DIX)
    assert p["label"] == "SqueezeMetrics" and p["date"] == ["2026-12-15", "2026-12-16"]
    assert p["gex"] == [-1169372756.17, -89168669.1] and p["price"] == [6893.46, 6974.08]


def test_parse_takes_other_vendors_columns_and_us_dates():
    p = gamma.parse_csv('\ufeffDate,Net GEX\n12/15/2026,"1,500,000"\n12/16/2026,\n12/17/2026,$2\n')
    assert p["label"] == "Imported CSV" and p["date"] == ["2026-12-15", "2026-12-17"] and p["gex"] == [1.5e6, 2.0]


@pytest.mark.parametrize("text, match", [
    ("<html>no</html>", "web page"), ("", "no header"), ("date,dix\n2026-01-01,1\n", "'gex' column"),
    ("date,gex\n2026-01-01,1\n2026-01-02,abc\n", "line 3"), ("date,gex\nsoon,1\n", "line 2"),
    ("date,gex\n2026-01-01,nan\n", "line 2"), ("date,gex\n2026-01-01,1\n", "fewer than two"),
])
def test_unusable_files_are_refused_with_the_reason(text, match):
    with pytest.raises(gamma.GammaImportError, match=match):
        gamma.parse_csv(text)


def test_a_bad_import_keeps_the_previous_one():
    gamma.save_import("SPX", DIX)
    with pytest.raises(gamma.GammaImportError):
        gamma.save_import("SPX", "nope")
    assert len(gamma.load_import("SPX")["date"]) == 2 and gamma.load_import("QQQ") is None


# ---------------------------------------------------------------- recorded


@pytest.mark.parametrize("fetched, session", [
    (_utc(2026, 11, 23, 17, 41), date(2026, 11, 23)),      # Monday 12:41 ET
    (_utc(2026, 8, 11, 13, 16), date(2026, 8, 10)),        # Tuesday 09:16 ET, before the open
    (_utc(2026, 12, 12, 22, 19), date(2026, 12, 11)),      # Saturday
    (_utc(2026, 12, 20, 6, 27), date(2026, 12, 18)),       # Sunday 01:27 ET
    (_utc(2026, 12, 21, 13, 0), date(2026, 12, 18)),       # Monday 08:00 ET
    (_utc(2026, 12, 19, 1, 0), date(2026, 12, 18)),        # Friday 20:00 ET, already Saturday in UTC
])
def test_session_of(fetched, session):
    assert gamma.session_of(fetched) == session


def test_net_gamma_is_the_total_compute_reports():
    chain = _chain("QQQ", datetime.now(timezone.utc))
    cfg = exposure.ExposureConfig(expiry_window="60dte")
    assert exposure.net_gamma(chain, cfg) == pytest.approx(exposure.compute(chain, cfg).totals["gex"])


def test_net_gamma_can_leave_out_contracts_expiring_by_a_date():
    chain = _chain("QQQ", datetime.now(timezone.utc))
    cfg = exposure.ExposureConfig(expiry_window="all")
    days = np.unique(chain.expiry.astype("datetime64[D]"))
    kept = chain.subset(chain.expiry.astype("datetime64[D]") > days[0])
    assert exposure.net_gamma(chain, cfg, after=days[0].item()) == pytest.approx(exposure.net_gamma(kept, cfg))
    assert exposure.net_gamma(chain, cfg, after=days[-1].item()) is None


def test_recorded_is_one_point_per_session_from_real_chains_only(tmp_path):
    store = ChainStore(tmp_path / "c.db")
    now = datetime.now(timezone.utc)
    friday = _utc(2026, 12, 18, 18, 0)
    empty = _chain("QQQ", now)
    empty.open_interest = np.zeros_like(empty.open_interest)
    store.save(_chain("QQQ", friday), "schwab")
    late = _chain("QQQ", _utc(2026, 12, 20, 6, 0))         # the weekend: Friday again, and newer
    late.open_interest = late.open_interest * 2
    store.save(late, "schwab")
    store.save(_chain("QQQ", _utc(2026, 12, 16, 18, 0)), "mock")
    store.save(empty, "schwab", day=date(2026, 12, 1))
    rows = gamma.recorded(store, "QQQ")
    assert [r["session"] for r in rows] == ["2026-12-18"] and rows[0]["fetched_at"].startswith("2026-12-20")


def test_recorded_computes_a_snapshot_once_until_it_changes(tmp_path, monkeypatch):
    store = ChainStore(tmp_path / "c.db")
    store.save(_chain("SPX", _utc(2026, 12, 17, 15, 0)), "schwab")
    first = gamma.recorded(store, "SPX")
    loads = []
    real = store.load
    monkeypatch.setattr(store, "load", lambda *a: loads.append(a) or real(*a))
    assert gamma.recorded(store, "SPX") == first and not loads
    store.save(_chain("SPX", _utc(2026, 12, 17, 20, 0)), "schwab")     # same day, fetched again
    assert gamma.recorded(store, "SPX")[0]["fetched_at"].startswith("2026-12-17T20") and len(loads) == 1
    monkeypatch.setattr(gamma, "METHOD", "2:changed")
    gamma.recorded(store, "SPX")
    assert len(loads) == 2


# --------------------------------------------------------------- endpoints


class Feed(MockProvider):
    """The mock's chains under a real provider's name, so they are recorded."""
    name = "schwab"
    calls = 0

    def get_chain(self, instrument, *, max_dte=None):
        type(self).calls += 1
        return super().get_chain(instrument, max_dte=max_dte)


@pytest.fixture
def client(tmp_path):
    set_provider(CachedProvider(MockProvider(), ChainStore(tmp_path / "g.db")))
    with TestClient(app) as c:
        yield c


def test_mock_mode_never_records_synthetic_gamma(client):
    d = client.get("/api/gamma/history?symbol=QQQ&record=true").json()
    assert d["available"] is False and "no QQQ chain" in d["reason"]


def test_record_fetches_once_and_adds_the_session(client, tmp_path):
    Feed.calls = 0
    set_provider(CachedProvider(Feed(), ChainStore(tmp_path / "f.db")))
    assert client.get("/api/gamma/history?symbol=QQQ").json()["available"] is False and Feed.calls == 0
    for _ in range(2):
        d = client.get("/api/gamma/history?symbol=QQQ&record=true").json()
        assert d["available"] and d["source"] == "gexdash" and len(d["date"]) == 1
    assert Feed.calls == 1


def test_a_failed_fetch_still_serves_the_history(client, tmp_path):
    class Down(Feed):
        def get_chain(self, instrument, *, max_dte=None):
            raise ProviderError("login expired")

    set_provider(CachedProvider(Down(), ChainStore(tmp_path / "d.db")))
    gamma.save_import("SPX", DIX)
    d = client.get("/api/gamma/history?record=true").json()
    assert d["available"] and any("login expired" in n for n in d["notes"])


def test_import_then_choose_a_source(client):
    r = client.post("/api/gamma/import", json={"symbol": "spx", "csv": DIX})
    assert r.status_code == 200 and r.json()["count"] == 2 and r.json()["last"] == "2026-12-16"
    d = client.get("/api/gamma/history").json()
    assert d["source"] == "imported" and d["source_label"] == "SqueezeMetrics" and d["gex"][-1] < 0
    assert any("not Nomura" in n for n in d["notes"]) and [s["key"] for s in d["sources"]] == ["imported", "gexdash"]
    assert client.get("/api/gamma/history?source=gexdash").json()["available"] is False
    # A remembered choice of a source that is gone falls back, rather than failing.
    assert client.get("/api/gamma/history?symbol=QQQ&source=imported").json()["source"] == "gexdash"


def test_bad_requests_say_why(client):
    r = client.post("/api/gamma/import", json={"symbol": "SPX", "csv": "a,b\n1,2\n"})
    assert r.status_code == 422 and "'gex' column" in r.json()["detail"]
    assert client.post("/api/gamma/import", json={"symbol": "../x", "csv": DIX}).status_code == 400
    assert client.get("/api/gamma/history?symbol=SPY").status_code == 400


# ------------------------------------------------------------ gammahist.js


def test_js_helpers():
    if not NODE:
        pytest.skip("node is not installed")
    script = (STATIC / "gammahist.js").read_text() + """
const eq = (got, want, what) => {
  if (JSON.stringify(got) !== JSON.stringify(want))
    throw new Error(`${what}: got ${JSON.stringify(got)}, want ${JSON.stringify(want)}`);
};
eq([13.7e9, -4.6e9, 0, -2e7, null].map((v) => ghMoney(v)), ["13.7B", "(4.6B)", "0.0", "0.0", "—"], "money");
const days = ["2018-12-31", "2019-01-02", "2025-12-18", "2025-12-19", "2026-12-18"];
eq(["All", "2019", "1Y"].map((r) => ghRangeStart(days, r)), [0, 1, 2], "range starts");
eq(ghSegments(days), [[0, 1], [2, 3], [4, 4]], "the line breaks at gaps");
eq(ghSegments([]), [], "no days, no runs");
const t = days.map(ghTime);
eq([ghNearest(t, -Infinity), ghNearest(t, t[2] + 1), ghNearest(t, t[3] - 1), ghNearest(t, Infinity)], [0, 2, 3, 4], "nearest day");
eq(ghPercentile([1, 2, 3]), null, "too few days for a percentile");
eq(ghPercentile([...Array(100).keys(), 49.5]), 50, "half the days are lower");
const ticks = ghDateTicks(Date.UTC(2019, 0, 2), Date.UTC(2026, 11, 18), 10);
if (ticks.length > 10 || ticks.length < 4) throw new Error("tick count " + ticks.length);
eq(ghDateTicks(Date.UTC(2026, 7, 10), Date.UTC(2026, 11, 18), 8).map((k) => k.label), ["Sep ’26", "Oct ’26", "Nov ’26", "Dec ’26"], "months");
console.log("ok");
"""
    r = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr or r.stdout
