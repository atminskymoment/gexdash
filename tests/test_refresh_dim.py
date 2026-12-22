"""Charts do not fade on refresh (ui.js uiBusy, technicals.js, vix.js, app.js).

A timed refresh leaves the chart alone, however slow, and if it fails the
chart stays with a note. A load the reader asked for dims the chart only if
it takes longer than UI_BUSY_DELAY_MS, and then for at least UI_BUSY_HOLD_MS.
The loaders run under node with a fetch the test answers and a fake clock.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "gexdash" / "static"
NODE = shutil.which("node")

HARNESS = """
const mem = {};
globalThis.localStorage = { getItem: (k) => mem[k] ?? null, setItem: (k, v) => { mem[k] = String(v); } };
// A fake clock: timers run only when tick() reaches them.
let clock = 0, timers = [], nextId = 1;
globalThis.setTimeout = (fn, ms = 0) => { const id = nextId++; timers.push({ id, at: clock + ms, fn }); return id; };
globalThis.clearTimeout = (id) => { timers = timers.filter((t) => t.id !== id); };
Object.defineProperty(globalThis, "performance", { value: { now: () => clock }, configurable: true });
function tick(ms) {
  const end = clock + ms;
  for (;;) {
    timers.sort((a, b) => a.at - b.at);
    if (!timers.length || timers[0].at > end) break;
    const t = timers.shift();
    clock = t.at;
    t.fn();
  }
  clock = end;
}
// Elements, and a fetch the test answers.
const el = () => { const c = new Set(); return { textContent: "", innerHTML: "",
  classList: { add: (k) => c.add(k), remove: (k) => c.delete(k), contains: (k) => c.has(k) } }; };
const els = {};
const $ = (id) => (els[id] ||= el());
const esc = (s) => String(s);
const pending = [];
globalThis.fetch = (url) => new Promise((resolve) => pending.push({ url, resolve }));
const answer = (body, status = 200) => pending.shift().resolve({ ok: status === 200, status, json: async () => body });
const settle = () => new Promise((r) => setImmediate(r));
// What the loaders reach in other files.
const state = { view: "elsewhere" };
const stud = { loaded: true };
const studEnabledIds = () => [];
const studNotes = () => [];
const pbarNotes = () => [];
const play = { wanted: {} };
const loadPlaybook = () => {};
const ok = (cond, what) => { if (!cond) throw new Error(what); };
const dimmed = (id) => $(id).classList.contains("stale");
"""

SERIES = '{ available: true, symbol: "SPY", range: "5D", interval: "5m", close: [1, 2, 3] }'


def run_js(checks: str) -> None:
    if not NODE:
        pytest.skip("node is not installed")
    script = HARNESS + "".join((STATIC / f).read_text() for f in ("tz.js", "ui.js", "technicals.js", "vix.js")) + f"""
const SERIES = {SERIES};
(async () => {{
  tech.symbol = "SPY"; tech.range = "5D"; tech.interval = "5m";
{checks}
  console.log("ok");
}})().catch((e) => {{ console.error(e.stack || e); process.exit(1); }});
"""
    r = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr or r.stdout


# ----------------------------------------------------------------------
# uiBusy
# ----------------------------------------------------------------------


def test_a_quick_load_never_dims():
    run_js("""
  // Under ~1s a wait keeps the reader's flow; an indicator that flashes is
  // the distraction (NN/g). Hold long enough not to flicker.
  ok(UI_BUSY_DELAY_MS >= 400 && UI_BUSY_DELAY_MS <= 1000, `delay ${UI_BUSY_DELAY_MS}`);
  ok(UI_BUSY_HOLD_MS >= 300, `hold ${UI_BUSY_HOLD_MS}`);
  const done = uiBusy($("x"));
  tick(400); done(); tick(5000);
  ok(!dimmed("x"), "answered in 400ms: nothing changed");
""")


def test_a_slow_load_dims_after_the_delay_and_holds_it():
    run_js("""
  const done = uiBusy($("x"));
  tick(UI_BUSY_DELAY_MS - 1); ok(!dimmed("x"), "not yet");
  tick(1); ok(dimmed("x"), "dimmed at the delay");
  tick(100); done();
  ok(dimmed("x"), "held after a load that ends just after the delay");
  tick(UI_BUSY_HOLD_MS - 101); ok(dimmed("x"), "still held");
  tick(1); ok(!dimmed("x"), "cleared once held long enough");
  const late = uiBusy($("x"));
  tick(UI_BUSY_DELAY_MS + UI_BUSY_HOLD_MS + 10); late();
  ok(!dimmed("x"), "a load that outlasted the hold clears at once");
""")


def test_only_the_newest_load_clears_the_dim():
    run_js("""
  const a = uiBusy($("x"));
  tick(UI_BUSY_DELAY_MS + 100);
  const b = uiBusy($("x"));
  a(); tick(2000); ok(dimmed("x"), "an overtaken load does not clear the newer one's dim");
  b(); ok(!dimmed("x"), "the newest does");
  const c = uiBusy($("x"));
  tick(UI_BUSY_DELAY_MS); c();                       // hold pending
  const d = uiBusy($("x"));
  tick(UI_BUSY_HOLD_MS + 100); ok(dimmed("x"), "a load started during the hold keeps the view dimmed");
  d(); ok(!dimmed("x"), "until it ends");
""")


# ----------------------------------------------------------------------
# The Chart view
# ----------------------------------------------------------------------


def test_a_timed_chart_refresh_never_dims_however_slow():
    run_js("""
  const p = loadTechnicals({ background: true });
  tick(10_000);
  ok(!dimmed("tech-chart"), "a timed refresh left the chart alone");
  answer(SERIES); await p;
  ok(tech.data.available && !dimmed("tech-chart"), "and drew the new data");
""")


def test_a_chart_load_the_reader_asked_for_dims_only_when_slow():
    run_js("""
  let p = loadTechnicals();
  tick(UI_BUSY_DELAY_MS - 200); answer(SERIES); await p; tick(5000);
  ok(!dimmed("tech-chart"), "a quick answer: no dim at all");
  p = loadTechnicals();
  tick(UI_BUSY_DELAY_MS + 100); ok(dimmed("tech-chart"), "slow: dimmed");
  answer(SERIES); await p;
  tick(UI_BUSY_HOLD_MS); ok(!dimmed("tech-chart"), "cleared after the hold");
""")


def test_a_timed_refresh_that_overtakes_a_slow_load_still_clears_its_dim():
    run_js("""
  const asked = loadTechnicals();
  tick(UI_BUSY_DELAY_MS + 100);
  const timed = loadTechnicals({ background: true });
  answer(SERIES); await asked; tick(2000);
  ok(dimmed("tech-chart"), "the overtaken answer is dropped; the newer load is still out");
  answer(SERIES); await timed; tick(UI_BUSY_HOLD_MS);
  ok(!dimmed("tech-chart"), "the newest answer clears the dim");
""")


def test_a_failed_timed_refresh_keeps_the_chart_and_says_so():
    run_js("""
  let p = loadTechnicals(); answer(SERIES); await p;
  const drawn = tech.data;
  state.view = "chart";
  p = loadTechnicals({ background: true }); answer({ detail: "Schwab answered 502" }, 502); await p;
  ok(tech.data === drawn, "the chart on screen stays");
  ok(/refresh at .* failed \\(Schwab answered 502\\); this is the chart from /.test($("tech-note").textContent),
     $("tech-note").textContent);
  state.view = "elsewhere";
  p = loadTechnicals({ background: true }); answer(SERIES); await p;
  ok(tech.refreshFailed === null && tech.data !== drawn, "the next good refresh replaces it and the note goes");
  p = loadTechnicals(); answer({ detail: "no such symbol" }, 404); await p;
  ok(!tech.data.available && tech.data.reason === "no such symbol", "a load the reader asked for shows its failure");
""")


def test_a_failed_timed_refresh_of_another_series_is_shown():
    run_js("""
  let p = loadTechnicals(); answer(SERIES); await p;
  tech.symbol = "QQQ";                               // the reader moved on; its load failed
  p = loadTechnicals({ background: true }); answer({ detail: "down" }, 502); await p;
  ok(!tech.data.available, "SPY's chart is not kept under QQQ's name");
""")


# ----------------------------------------------------------------------
# The VIX view
# ----------------------------------------------------------------------


def test_the_vix_index_chart_dims_only_when_asked_and_slow_and_survives_a_failed_refresh():
    run_js("""
  const IX = { available: true, symbol: "VIX1D", range: "3M", close: [14, 15] };
  let p = loadVixIndex({ background: true }); tick(10_000);
  ok(!dimmed("vix-ix-chart"), "a timed refresh never dims");
  answer(IX); await p;
  p = loadVixIndex(); tick(UI_BUSY_DELAY_MS + 50);
  ok(dimmed("vix-ix-chart"), "a slow tab change dims");
  answer(IX); await p; tick(UI_BUSY_HOLD_MS);
  ok(!dimmed("vix-ix-chart"), "and clears");
  const drawn = vix.ix;
  p = loadVixIndex({ background: true }); answer({ detail: "CBOE down" }, 502); await p;
  ok(vix.ix === drawn && /failed \\(CBOE down\\)/.test(vix.ixFailed), "the chart stays, with a note");
  p = loadVixTerm({ background: true }); answer({ available: true, contracts: [] }); await p;
  const term = vix.ts;
  p = loadVixTerm({ background: true }); answer({ detail: "CBOE down" }, 502); await p;
  ok(vix.ts === term && /failed/.test(vix.tsFailed), "the term structure too");
""")


# ----------------------------------------------------------------------
# Every caller
# ----------------------------------------------------------------------


def test_only_uibusy_dims_a_view_and_every_timed_refresh_is_a_background_one():
    sources = {f.name: f.read_text() for f in STATIC.glob("*.js")}
    for name, js in sources.items():
        if name != "ui.js":
            assert not re.search(r"""classList\.(add|toggle)\(["']stale["']""", js), f"{name} dims a view itself"
    tech, vix, hours = sources["technicals.js"], sources["vix.js"], sources["hours.js"]
    timer = tech[tech.index("function startTechTimer"):tech.index("function stopTechTimer")]
    assert "loadTechnicals({ background: true })" in timer
    timer = vix[vix.index("function startVixTimer"):vix.index("function stopVixTimer")]
    assert "loadVix({ background: true })" in timer
    opens = hours[hours.index("function mktRefreshOnOpen"):]
    assert "loadTechnicals({ background: true })" in opens and "loadVix({ background: true })" in opens
