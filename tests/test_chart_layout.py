"""Price-chart layout helpers in static/technicals.js, run under node.

Two things a screenshot shows going wrong and nothing else catches: the
volume profile drawn over the newest candles, and a price-scale drag that
collapses the axis or runs it off to infinity.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "gexdash" / "static"
NODE = shutil.which("node")


def run_js(checks: str) -> None:
    if not NODE:
        pytest.skip("node is not installed")
    # technicals.js reads tz.js helpers at load; nothing else runs until called.
    script = (STATIC / "tz.js").read_text() + (STATIC / "technicals.js").read_text() + """
const near = (got, want, what, tol = 1e-9) => {
  if (!(Math.abs(got - want) <= tol)) throw new Error(`${what}: got ${got}, want ${want}`);
};
""" + checks + '\nconsole.log("ok");\n'
    r = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr or r.stdout


def test_volume_profile_keeps_ten_bars_clear_of_the_data():
    run_js("""
for (const innerW of [400, 700, 900, 1400, 2200]) {
  for (const n of [5, 22, 63, 252, 1000, 2500]) {
    const pad = Math.min(TECH_RIGHT_PAD_PX, innerW * 0.25);
    const zone = Math.round(Math.min(Math.max(innerW * 0.14, 56), 160));
    const bw = techBarWidth(innerW, n, pad, zone, TECH_PROFILE_GAP_BARS);
    const free = innerW - n * bw;                 // right of the last slot
    if (free - zone < TECH_PROFILE_GAP_BARS * bw - 1e-9)
      throw new Error(`innerW ${innerW}, n ${n}: ${((free - zone) / bw).toFixed(2)} bars between data and profile`);
    if (free < pad - 1e-9) throw new Error(`innerW ${innerW}, n ${n}: less than the base right pad`);
    if (!(bw > 0)) throw new Error("bar width must stay positive");
  }
}
if (TECH_PROFILE_GAP_BARS < 10) throw new Error("the gap is at least 10 bars");
// No profile: the plain layout, unchanged.
near(techBarWidth(900, 100, 112), (900 - 112) / 100, "plain width");
""")


def test_price_scale_range_scales_about_its_middle_and_is_clamped():
    run_js("""
let [lo, hi] = techScaleRange(100, 110, 2);
near(lo, 95, "shrink lo"); near(hi, 115, "shrink hi");
[lo, hi] = techScaleRange(100, 110, 0.5);
near(lo, 102.5, "expand lo"); near(hi, 107.5, "expand hi");
// A huge drag neither collapses the range nor runs it away.
[lo, hi] = techScaleRange(100, 110, 1e-12);
if (!(hi - lo > 0)) throw new Error("collapsed to a line");
[lo, hi] = techScaleRange(100, 110, 1e12);
if (!Number.isFinite(lo) || !Number.isFinite(hi) || hi - lo > 105 * 100 + 1) throw new Error("ran away: " + [lo, hi]);
// Drag direction: down shrinks (factor > 1), up expands, none is identity.
near(techAxisFactor(0), 1, "no drag");
if (!(techAxisFactor(40) > 1 && techAxisFactor(-40) < 1)) throw new Error("drag direction");
near(techAxisFactor(40) * techAxisFactor(-40), 1, "up then down returns", 1e-12);
""")


def test_both_price_charts_have_price_scale_controls():
    html = (STATIC / "index.html").read_text()
    for ids in (("yscale-shrink", "yscale-expand", "yscale-auto"), ("tech-yshrink", "tech-yexpand", "tech-yauto")):
        for i in ids:
            assert f'id="{i}"' in html
    css = (STATIC / "styles.css").read_text()
    assert ".y-gutter" in css and "ns-resize" in css
