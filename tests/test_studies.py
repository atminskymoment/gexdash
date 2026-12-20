"""User studies: storage, the /api/studies endpoints, the Chart view's
``studies=`` parameter (gexdash/studies.py, server.py), and the drawing
helpers in static/studies.js under node.

A study runs over the same bars as the built-in indicators, warm-up and all,
so a study that writes out MACD must reproduce the chart's own MACD on every
bar drawn; and one that cannot run must leave the rest of the chart intact.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from gexdash import studies
from gexdash.providers.mock import MockProvider
from gexdash.server import app, set_provider
from gexdash.store import CachedProvider, ChainStore

STATIC = Path(__file__).resolve().parents[1] / "gexdash" / "static"
NODE = shutil.which("node")

MACD_SCRIPT = """# MACD, written out
declare lower;
input fastLength = 12;
input slowLength = 26;
input mode = {default Line, Zero};
def m = ExpAverage(close, fastLength) - ExpAverage(close, slowLength);
plot Value = if mode == mode.Line then m else 0;
plot ZeroLine = 0;
ZeroLine.SetDefaultColor(Color.GRAY);
AddLabel(yes, "MACD " + Round(m, 2), Color.CYAN);
"""


@pytest.fixture
def client(tmp_path):
    set_provider(CachedProvider(MockProvider(), ChainStore(tmp_path / "t.db")))
    with TestClient(app) as c:
        yield c


# ----------------------------------------------------------------------
# Storage
# ----------------------------------------------------------------------


def test_the_store_is_created_on_the_first_save_under_gexdash_home(tmp_path):
    home = Path(os.environ["GEXDASH_HOME"])
    assert studies.list_studies() == [] and not home.exists()
    s = studies.create({"script": MACD_SCRIPT})
    assert studies.studies_path() == home / "studies.json"
    assert json.loads((home / "studies.json").read_text())["studies"][0]["id"] == s["id"]
    assert s["name"] == "MACD, written out"          # from the first comment
    assert s["enabled"] and s["error"] is None
    assert s["summary"]["plots"] == ["Value", "ZeroLine"] and s["summary"]["lower"]


def test_inputs_are_checked_and_kept_by_their_written_name():
    s = studies.create({"name": "m", "script": MACD_SCRIPT, "inputs": {"FASTLENGTH": "8", "nope": 1}})
    assert s["inputs"] == {"fastLength": 8}
    s = studies.update(s["id"], {"inputs": {"mode": "zero"}})
    assert s["inputs"] == {"mode": "Zero"}
    with pytest.raises(studies.ThinkScriptError, match="not one of"):
        studies.update(s["id"], {"inputs": {"mode": "Histogram"}})
    # A new script drops overrides it no longer declares.
    s = studies.update(s["id"], {"script": "plot p = close;"})
    assert s["inputs"] == {}


def test_a_script_that_cannot_run_is_not_saved():
    with pytest.raises(studies.ThinkScriptError) as e:
        studies.create({"script": "plot p = close +;"})
    assert e.value.line == 1
    assert studies.list_studies() == []


def test_a_corrupt_store_reads_as_empty():
    path = studies.studies_path()
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    assert studies.list_studies() == []


# ----------------------------------------------------------------------
# Endpoints
# ----------------------------------------------------------------------


def test_crud(client):
    assert client.get("/api/studies").json()["studies"] == []
    v = client.post("/api/studies/validate", json={"script": "plot p = Foo(close);"}).json()
    assert v["ok"] is False and v["error"]["line"] == 1 and "foo()" in v["error"]["text"]
    assert client.post("/api/studies/validate", json={"script": MACD_SCRIPT}).json()["ok"] is True

    r = client.post("/api/studies", json={"name": "Bad", "script": "def a = MACD();"})
    assert r.status_code == 422 and r.json()["detail"]["col"] == 9

    s = client.post("/api/studies", json={"name": "MACD", "script": MACD_SCRIPT}).json()
    assert client.put(f"/api/studies/{s['id']}", json={"enabled": False}).json()["enabled"] is False
    assert client.put("/api/studies/nope", json={"enabled": True}).status_code == 404
    assert [x["name"] for x in client.get("/api/studies").json()["studies"]] == ["MACD"]
    assert client.delete(f"/api/studies/{s['id']}").json() == {"ok": True}
    assert client.delete(f"/api/studies/{s['id']}").status_code == 404


@pytest.mark.parametrize("interval, rng", [("1D", "1Y"), ("5m", "5D"), ("1W", "5Y")])
def test_a_study_reproduces_the_charts_own_macd_on_every_bar(client, interval, rng):
    sid = client.post("/api/studies", json={"name": "MACD", "script": MACD_SCRIPT}).json()["id"]
    d = client.get(f"/api/technicals?symbol=SPY&range={rng}&interval={interval}&studies={sid}").json()
    block = d["studies"][0]
    assert block["error"] is None and block["lower"] is True
    value = block["plots"][0]["values"]
    assert len(value) == len(d["close"])                       # trimmed to the window
    chart = d["series"]["macd"]
    pairs = [(a, b) for a, b in zip(value, chart) if b is not None]
    assert len(pairs) > len(chart) // 2
    assert max(abs(a - b) for a, b in pairs) < 1e-6          # payload rounding
    assert block["labels"][0]["text"].startswith("MACD ") and block["labels"][0]["color"] == "#22d3ee"
    assert block["plots"][1]["color"] == "#9e9e9e"


def test_aggregation_period_follows_the_bar_size(client):
    script = "declare lower; plot p = GetAggregationPeriod();"
    sid = client.post("/api/studies", json={"name": "agg", "script": script}).json()["id"]
    for interval, rng, ms in [("5m", "5D", 300_000), ("1h", "3M", 3_600_000),
                              ("1D", "1Y", 86_400_000), ("1W", "5Y", 604_800_000)]:
        d = client.get(f"/api/technicals?symbol=QQQ&range={rng}&interval={interval}&studies={sid}").json()
        assert d["studies"][0]["plots"][0]["values"][-1] == ms, interval


def test_a_broken_or_missing_study_leaves_the_chart_drawn(client):
    sid = client.post("/api/studies", json={"name": "big", "script": "input n = 5; plot p = Average(close, n);",
                                            "inputs": {"n": 6000}}).json()["id"]
    d = client.get(f"/api/technicals?symbol=QQQ&range=1Y&interval=1D&studies={sid},gone").json()
    assert d["available"] is True and len(d["series"]["macd"]) == len(d["close"])
    assert "outside 1..5000" in d["studies"][0]["error"]["text"]
    assert d["studies"][1] == {"id": "gone", "name": "gone",
                               "error": {"message": "no such study", "text": "no such study"}}
    # A script that parses but fails while running is reported the same way.
    bad = client.post("/api/studies", json={"name": "zero", "script": "input n = 0;\nplot p = Average(close, 10 / n);"})
    d = client.get(f"/api/technicals?symbol=QQQ&range=1Y&interval=1D&studies={bad.json()['id']}").json()
    assert d["available"] is True and d["series"]["macd"][-1] is not None
    assert "finite" in d["studies"][0]["error"]["text"] and d["studies"][0]["plots"] == []
    # Without the parameter there is no block at all.
    assert "studies" not in client.get("/api/technicals?symbol=QQQ&range=1Y&interval=1D").json()


# ----------------------------------------------------------------------
# static/studies.js under node
# ----------------------------------------------------------------------


def run_js(checks: str) -> None:
    if not NODE:
        pytest.skip("node is not installed")
    script = (STATIC / "tz.js").read_text() + (STATIC / "technicals.js").read_text() + \
        (STATIC / "studies.js").read_text() + """
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
const eq = (got, want, what) => {
  if (JSON.stringify(got) !== JSON.stringify(want))
    throw new Error(`${what}: got ${JSON.stringify(got)}, want ${JSON.stringify(want)}`);
};
""" + checks + '\nconsole.log("ok");\n'
    r = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr or r.stdout


def test_js_scale_fits_the_visible_plots():
    run_js("""
const line = (values, style = "line") => ({ values, style, colour: "#000" });
eq(studScale([line([1, 3, null, 2])], 0, 4), { lo: 1 - 0.12, hi: 3 + 0.12 }, "padded 6%");
eq(studScale([line([5, 100, 7])], 0, 1), { lo: 4.5, hi: 5.5 }, "flat: 10% room");
eq(studScale([line([1, 2]), line([0, 1], "bool_arrow_up")], 0, 2).lo, 1 - 0.06, "booleans not scaled");
eq(studScale([line([2, 3], "histogram")], 0, 2).lo < 0, true, "histogram keeps zero");
eq(studScale([line([null, null])], 0, 2), null, "nothing to draw");
""")


def test_js_hides_plots_with_no_values_and_maps_colours():
    run_js("""
const s = { plots: [
  { name: "a", values: [1, 2], color: "#c85028" },
  { name: "guide", values: [null, null], color: "#616161" },
  { name: "b", values: [1, 2], color: null },
  { name: "w", values: [1, 2], color: "#ffffff" },
  { name: "h", values: [1, 2], color: null, hidden: true },
] };
eq(studVisible(s).map((p) => [p.name, p.colour]),
   [["a", "#c85028"], ["b", "var(--series-violet)"], ["w", "var(--text-primary)"]], "visible: palette by script position");
eq(studFmt(1234.5), "1,234.50", "large"); eq(studFmt(0.4123), "0.4123", "small");
eq(studFmt(null), "—", "missing"); eq(studTick(0.5, 0.5), "0.5", "tick");
eq(studOverrides([{ name: "n", type: "number", default: 5 }, { name: "m", type: "enum", default: "Auto" },
                  { name: "b", type: "boolean", default: true }],
                 { n: 5, m: "daily", b: false }), { m: "daily", b: false }, "only changed inputs");
""")


def test_js_lower_pane_markup_and_title():
    run_js("""
const study = { id: "x1", name: "Osc <1>", lower: true, labels: [{ text: "hi", color: "#ff3333" }],
  plots: [{ name: "Hist", values: [-1, 2, 3], color: null, style: "histogram", weight: 1 },
          { name: "Up", values: [0, 1, 0], color: "#22c55e", style: "bool_arrow_up", weight: 1 }] };
const d = { studies: [study, { id: "bad", error: { text: "line 1" }, name: "B" }] };
eq(studLowerPanes(d).map((s) => s.id), ["x1"], "errors get no pane");
const out = studPaneMarkup(study, { lo: 0, hi: 3, last: 2, x: (i) => 10 + i * 10, bw: 10,
                                    left: 0, right: 100, padR: 78, top: 0, bottom: 100 });
const svg = out.parts.join("");
eq((svg.match(/stud-hist/g) || []).length, 3, "three bars");
eq((svg.match(/stud-arrow/g) || []).length, 1, "one arrow, where true");
eq(out.geom.lo < -1 && out.geom.hi > 3, true, "scale spans the values");
eq(out.tags.join("").includes("3.000"), true, "last value tagged");
const title = studTitle(d, "x1", 1);
eq(title.includes("Osc &lt;1&gt;") && title.includes("2.000") && title.includes(">hi<"), true, title);
eq(studNotes(d), ["Study B: line 1."], "notes");
""")


def test_index_loads_studies_js_after_technicals_and_before_app():
    html = (STATIC / "index.html").read_text()
    assert html.index("/static/technicals.js") < html.index("/static/studies.js") < html.index("/static/app.js")
    for el in ("tech-studies", "stud-dialog", "stud-script", "stud-file", "stud-inputs", "stud-check"):
        assert f'id="{el}"' in html
