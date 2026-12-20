"""static/hours.js: when the page may refresh by itself, and that every
view's timer asks."""

from __future__ import annotations

import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from gexdash.sessions import EXCHANGE_TZ

STATIC = Path(__file__).resolve().parents[1] / "gexdash" / "static"
NODE = shutil.which("node")


def run_js(checks: str, *files: str) -> None:
    if not NODE:
        pytest.skip("node is not installed")
    script = "".join((STATIC / f).read_text() for f in ("tz.js", "hours.js", *files)) + """
const eq = (a, b, what) => { if (JSON.stringify(a) !== JSON.stringify(b)) throw new Error(`${what}: ${JSON.stringify(a)} != ${JSON.stringify(b)}`); };
const state = { clockSkew: null };
""" + checks + '\nconsole.log("ok");\n'
    r = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr or r.stdout


def ms(*when: int) -> int:
    return int(datetime(*when, tzinfo=EXCHANGE_TZ).timestamp() * 1000)


def test_it_is_closed_from_friday_evening_to_sunday_evening():
    opens = ms(2026, 12, 20, 18)
    cases = [
        ((2026, 12, 18, 19, 59), None), ((2026, 12, 18, 20, 0), opens), ((2026, 12, 19, 12, 0), opens),
        ((2026, 12, 20, 0, 0), opens), ((2026, 12, 20, 17, 59), opens), ((2026, 12, 20, 18, 0), None),
        ((2026, 12, 21, 3, 0), None), ((2026, 12, 23, 17, 30), None),
        # The clocks change at 02:00 on these Sundays.
        ((2026, 3, 7, 12, 0), ms(2026, 3, 8, 18)), ((2026, 10, 31, 12, 0), ms(2026, 11, 1, 18)),
    ]
    run_js("".join(f"eq(mktReopens({ms(*at)}), {want if want else 'null'}, {str(at)!r});\n" for at, want in cases))


def test_the_countdown_reads_in_hours_and_minutes():
    run_js("""
eq([mktLeft(46 * 3600_000), mktLeft(13 * 3600_000 + 24.2 * 60_000), mktLeft(3600_000), mktLeft(42 * 60_000), mktLeft(900)],
   ["46h 0m", "13h 25m", "1h 0m", "42m", "1m"], "left");
""")


def test_every_views_timer_waits_for_the_market():
    run_js(f"""
const document = {{ hidden: false }}, loads = [], ticks = [];
setInterval = (fn) => ticks.push(fn); clearInterval = () => {{}};
loadTechnicals = () => loads.push("chart"); loadVix = () => loads.push("vix"); loadPlaybook = (v) => loads.push("play " + v);
const $ = () => ({{ addEventListener() {{}} }}), storeGet = () => null;
startTechTimer(); startVixTimer(); initPlaybook();
eq(ticks.length, 3, "timers");
tech.interval = "5m";
const run = (now) => {{ loads.length = 0; mktNow = () => now; for (const v of ["chart", "vix"]) {{ state.view = v; ticks.forEach((fn) => fn()); }} return [...loads]; }};
eq(run({ms(2026, 12, 19, 12)}), [], "Saturday");
eq(run({ms(2026, 12, 20, 18)}), ["chart", "play chart", "vix", "play vix"], "Sunday evening");
""", "technicals.js", "pbars.js", "playbook.js", "vix.js")


def test_index_loads_hours_js_before_the_views():
    html = (STATIC / "index.html").read_text()
    assert html.index("/static/tz.js") < html.index("/static/hours.js") < html.index("/static/technicals.js")
    assert 'id="clock-opens"' in html
