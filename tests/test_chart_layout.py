"""Price-chart layout helpers in static/technicals.js, run under node.

Two things a screenshot shows going wrong and nothing else catches: the
volume profile at another distance from the newest candle than its Profile
gap setting says (-10 to +10 bars), and a price-scale drag that collapses
the axis or runs it off to infinity.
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


def test_volume_profile_gap_is_kept_for_every_setting_from_minus_ten_to_ten():
    run_js("""
const layouts = [];
for (const innerW of [400, 700, 900, 1400, 2200])
  for (const n of [5, 22, 63, 252, 1000, 2500]) layouts.push([innerW, n]);
for (let gap = -10; gap <= 10; gap++) {
  for (const [innerW, n] of layouts) {
    const pad = Math.min(TECH_RIGHT_PAD_PX, innerW * 0.25);
    const zone = Math.round(Math.min(Math.max(innerW * 0.14, 56), 160));
    const bw = techBarWidth(innerW, n, pad, zone, gap);
    const at = `gap ${gap}, innerW ${innerW}, n ${n}`;
    if (!(bw > 0) || !Number.isFinite(bw)) throw new Error(`${at}: bar width ${bw}`);
    const free = innerW - n * bw;                 // right of the last slot
    const clear = (free - zone) / bw;             // bar slots between the data and the profile
    if (free < -1e-9) throw new Error(`${at}: the bars run past the price axis`);
    if (gap >= 0) {
      // At least `gap` slots clear, and never less than the base right pad.
      if (clear < gap - 1e-9) throw new Error(`${at}: ${clear.toFixed(2)} bars clear`);
      if (free < pad - 1e-9) throw new Error(`${at}: less than the base right pad`);
    } else {
      // The newest -gap slots run under the profile, unless that would take them past the axis.
      const want = Math.min(-gap, (zone / innerW) * n);
      near(-clear, want, `${at}: bars under the profile`, 1e-6);
    }
  }
}
// The default keeps the 10 clear bars the chart always had.
if (TECH_PROFILE_GAP_BARS !== 10) throw new Error("the default gap is 10 bars");
// More gap, narrower bars; a negative gap widens them.
if (!(techBarWidth(1400, 252, 112, 160, 10) < techBarWidth(1400, 252, 112, 160, 0))) throw new Error("gap 10 vs 0");
if (!(techBarWidth(1400, 252, 112, 160, -10) > techBarWidth(1400, 252, 112, 160, 0))) throw new Error("gap -10 vs 0");
// No profile: the plain layout, whatever the gap.
near(techBarWidth(900, 100, 112), (900 - 112) / 100, "plain width");
near(techBarWidth(900, 100, 112, 0, -10), (900 - 112) / 100, "plain width, negative gap");
""")


def test_profile_gap_setting_is_a_whole_number_from_minus_ten_to_ten():
    run_js("""
const cases = [["10", 10], ["0", 0], ["-10", -10], ["+3", 3], [" -4 ", -4], ["15", 10], ["-99", -10],
               ["", 10], ["abc", 10], ["2.5", 10], [null, 10], [undefined, 10], [7, 7], [-12, -10]];
for (const [raw, want] of cases) near(techProfileGap(raw), want, `techProfileGap(${JSON.stringify(raw)})`);
if (!Object.is(techProfileGap("-0"), 0)) throw new Error("-0 reads as 0");
""")


def test_chart_toolbar_has_the_profile_gap_field():
    html = (STATIC / "index.html").read_text()
    at = html.index('id="tech-profile-gap"')
    field = html[html.rindex("<input", 0, at):]
    field = field[:field.index(">")]
    for attr in ('type="number"', 'min="-10"', 'max="10"', 'step="1"', "aria-label="):
        assert attr in field, attr
    js = (STATIC / "technicals.js").read_text()
    assert 'techRemember("chart_profile_gap"' in js and 'read("chart_profile_gap"' in js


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
