"""thinkScript studies (gexdash/thinkscript.py).

Each function is pinned against a value worked independently here in numpy,
not against the interpreter's own helpers, and the documented edge rules
(NaN before a window fills, Highest over a partial window, the EMA seed,
HighestAll over the chart's window only) are each checked by name. Scripts
the subset cannot run must fail with the construct's name and its line and
column, never run as something else.
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from gexdash import thinkscript as ts
from gexdash.thinkscript import ThinkScriptError


def bars(n=300, seed=7, agg=86_400_000, window_start=0):
    rng = np.random.default_rng(seed)
    c = 100 + np.cumsum(rng.normal(0, 1, n))
    o = c + rng.normal(0, 0.3, n)
    h = np.maximum(o, c) + np.abs(rng.normal(0, 0.5, n))
    l = np.minimum(o, c) - np.abs(rng.normal(0, 0.5, n))
    v = rng.integers(100_000, 1_000_000, n).astype(float)
    return ts.Bars(o, h, l, c, v, aggregation_ms=agg, window_start=window_start)


def plot(script, b=None, inputs=None, k=0):
    r = ts.evaluate(script, b or bars(), inputs)
    return r.plots[k]["values"]


def ema_oracle(x, n):
    a = 2 / (n + 1)
    out = np.empty(len(x))
    out[0] = x[0]
    for i in range(1, len(x)):
        out[i] = out[i - 1] + a * (x[i] - out[i - 1])
    return out


def close_all(a, b, tol=1e-9):
    a, b = np.asarray(a, float), np.asarray(b, float)
    assert a.shape == b.shape
    assert np.array_equal(np.isnan(a), np.isnan(b)), "NaN positions differ"
    m = ~np.isnan(a)
    assert np.max(np.abs(a[m] - b[m]), initial=0) <= tol


# ----------------------------------------------------------------------
# Functions against numpy
# ----------------------------------------------------------------------


def test_macd_is_the_two_emas_seeded_at_the_first_close():
    b = bars()
    got = plot("plot m = ExpAverage(close, 12) - ExpAverage(close, 26);", b)
    close_all(got, ema_oracle(b.close, 12) - ema_oracle(b.close, 26))


def test_average_sum_and_stdev_wait_for_a_full_window():
    b = bars(60)
    c = b.close
    want = np.full(60, np.nan)
    for i in range(9, 60):
        want[i] = c[i - 9:i + 1].mean()
    close_all(plot("plot a = Average(close, 10);", b), want)
    close_all(plot("plot s = Sum(close, 10);", b), want * 10, 1e-7)
    sd = np.full(60, np.nan)
    for i in range(9, 60):
        sd[i] = c[i - 9:i + 1].std()          # population, as thinkorswim's StDev
    close_all(plot("plot s = StDev(close, 10);", b), sd, 1e-7)


def test_highest_and_lowest_use_the_bars_there_are():
    b = bars(40)
    want_h = np.array([b.high[max(0, i - 4):i + 1].max() for i in range(40)])
    want_l = np.array([b.low[max(0, i - 4):i + 1].min() for i in range(40)])
    close_all(plot("plot h = Highest(high, 5);", b), want_h)
    close_all(plot("plot l = Lowest(low, 5);", b), want_l)


def test_highest_skips_nan_so_a_recursion_is_not_poisoned():
    # x is NaN on its first bar; Highest still has a value there from bar 1.
    got = plot("def x = close - close[1]; plot h = Highest(x, 3);", bars(10))
    assert math.isnan(got[0]) and not np.isnan(got[1:]).any()


def test_wilders_wma_and_true_range():
    b = bars(80)
    c, h, l = b.close, b.high, b.low
    w = np.empty(80)
    w[0] = c[0]
    for i in range(1, 80):
        w[i] = w[i - 1] + (c[i] - w[i - 1]) / 14
    close_all(plot("plot w = WildersAverage(close, 14);", b), w)
    wts = np.arange(1, 6)
    wma = np.full(80, np.nan)
    for i in range(4, 80):
        wma[i] = (c[i - 4:i + 1] * wts).sum() / wts.sum()
    close_all(plot("plot w = WMA(close, 5);", b), wma)
    close_all(plot("plot w = MovingAverage(AverageType.WEIGHTED, close, 5);", b), wma)
    tr = np.empty(80)
    tr[0] = h[0] - l[0]
    tr[1:] = np.maximum(h[1:], c[:-1]) - np.minimum(l[1:], c[:-1])
    close_all(plot("plot t = TrueRange(high, close, low);", b), tr)


def test_offsets_before_the_first_bar_are_nan():
    b = bars(20)
    got = plot("plot d = close - close[3];", b)
    assert np.isnan(got[:3]).all()
    close_all(got[3:], b.close[3:] - b.close[:-3])
    close_all(plot("plot d = GetValue(close, 2);", b)[2:], b.close[:-2])


def test_a_recursive_trailing_stop_matches_a_plain_loop():
    script = """
    input len = 12;
    input mult = 2.5;
    def band = mult * (Highest(high, len) - Lowest(low, len)) / len;
    def trail = CompoundValue(1, if close > trail[1] then Max(trail[1], close - band) else Min(trail[1], close + band), close);
    plot gap = CompoundValue(1, 0.25 * Log(close / trail) + 0.75 * gap[1], 0);
    """
    b = bars(250)
    c = b.close
    trail = np.zeros(250)
    gap = np.zeros(250)
    trail[0] = c[0]
    for i in range(1, 250):
        k = max(0, i - 11)
        band = 2.5 * (b.high[k:i + 1].max() - b.low[k:i + 1].min()) / 12
        last = trail[i - 1]
        trail[i] = max(last, c[i] - band) if c[i] > last else min(last, c[i] + band)
        gap[i] = 0.25 * math.log(c[i] / trail[i]) + 0.75 * gap[i - 1]
    assert (c > trail).any() and (c < trail).any(), "both branches run"
    close_all(plot(script, b), gap, 1e-12)


def test_two_definitions_that_feed_each_other_a_bar_apart():
    script = """
    def a = CompoundValue(1, b[1] + 1, 0);
    def b = a * 2;
    plot p = b;
    """
    got = plot(script, bars(5))
    # a: 0, 1, 3, 7, 15 ; b = 2a
    close_all(got, [0, 2, 6, 14, 30])


def test_highestall_covers_the_window_on_the_chart_only():
    b = bars(100, window_start=60)
    got = plot("plot p = close / HighestAll(close);", b)
    close_all(got, b.close / b.close[60:].max())


def test_crosses_and_boolean_logic():
    b = bars(120)
    f, s = ema_oracle(b.close, 5), ema_oracle(b.close, 20)
    up = np.zeros(120)
    up[1:] = (f[1:] > s[1:]) & (f[:-1] <= s[:-1])
    close_all(plot("plot x = ExpAverage(close, 5) crosses above ExpAverage(close, 20);", b), up)
    close_all(plot("plot x = Crosses(ExpAverage(close, 5), ExpAverage(close, 20), CrossingDirection.ABOVE);", b), up)
    close_all(plot("plot x = close > open and !(close < open) or no;", b), (b.close > b.open).astype(float))


def test_arithmetic_propagates_nan_and_division_by_zero():
    got = plot("plot p = (close - close) / (close - close);", bars(4))
    assert np.isnan(got).all()
    got = plot("plot p = if IsNaN(close[1]) then -1 else 1;", bars(4))
    close_all(got, [-1, 1, 1, 1])


# ----------------------------------------------------------------------
# Inputs, enums, aggregation
# ----------------------------------------------------------------------


ENUM_SCRIPT = """
declare lower;
input mode = {default Fast, "Slow one", Auto};
input len = 3;
input on = yes;
input price = close;
input kind = AverageType.SIMPLE;
def fastMode = if mode == mode.Auto then GetAggregationPeriod() < AggregationPeriod.DAY else mode == mode.Fast;
plot p = if !on then 0 else if fastMode then MovingAverage(kind, price, len) else 1;
AddLabel(yes, "mode " + (if fastMode then "fast" else "slow") + " " + Round(p, 2), Color.RED);
"""


def test_inputs_are_read_with_their_types_and_can_be_overridden():
    script = ts.parse(ENUM_SCRIPT)
    assert script.lower
    specs = {s["name"]: s for s in script.summary()["inputs"]}
    assert specs["mode"] == {"name": "mode", "type": "enum", "default": "Fast",
                             "options": ["Fast", "Slow one", "Auto"]}
    assert specs["len"]["default"] == 3 and specs["on"]["type"] == "boolean"
    assert specs["price"]["type"] == "price" and specs["kind"]["default"] == "SIMPLE"
    b = bars(30)
    sma3 = np.convolve(b.close, np.ones(3) / 3, "valid")
    close_all(plot(script, b)[2:], sma3)
    close_all(plot(script, b, {"mode": "slow one"}), np.ones(30))
    close_all(plot(script, b, {"on": False}), np.zeros(30))
    hl = (b.high + b.low) / 2
    close_all(plot(script, b, {"price": "hl2", "len": "3"})[2:], np.convolve(hl, np.ones(3) / 3, "valid"))
    with pytest.raises(ThinkScriptError, match="not one of"):
        ts.evaluate(script, b, {"mode": "Weekly"})
    with pytest.raises(ThinkScriptError, match="not a number"):
        ts.evaluate(script, b, {"len": "ten"})


def test_aggregation_period_lets_a_script_branch_on_the_bar_size():
    daily = ts.evaluate(ENUM_SCRIPT, bars(30), {"mode": "Auto"})
    five = ts.evaluate(ENUM_SCRIPT, bars(30, agg=300_000), {"mode": "Auto"})
    close_all(daily.plots[0]["values"], np.ones(30))
    assert not np.isnan(five.plots[0]["values"][2:]).any() and five.plots[0]["values"][-1] != 1
    assert daily.labels == [{"text": "mode slow 1", "color": "#ff3333"}]
    assert five.labels[0]["text"].startswith("mode fast ")
    assert ts.AGGREGATION["five_min"] == 300_000 and ts.AGGREGATION["day"] == 86_400_000


def test_plot_styles_are_read():
    script = ts.parse("""
    plot a = close;
    a.SetDefaultColor(CreateColor(200, 80, 40));
    a.SetLineWeight(3);
    plot b = close > open;
    b.SetPaintingStrategy(PaintingStrategy.BOOLEAN_ARROW_UP);
    b.AssignValueColor(if close > open then Color.GREEN else Color.RED);
    plot c = 50;
    c.SetStyle(Curve.SHORT_DASH);
    c.Hide();
    plot d = volume;
    d.SetPaintingStrategy(PaintingStrategy.HISTOGRAM);
    """)
    r = ts.evaluate(script, bars(10))
    styles = [(p["name"], p["color"], p["weight"], p["style"], p["hidden"]) for p in r.plots]
    assert styles == [("a", "#c85028", 3, "line", False), ("b", None, 1, "bool_arrow_up", False),
                      ("c", None, 1, "dashes", True), ("d", None, 1, "histogram", False)]
    assert not script.lower
    assert any("AssignValueColor" in n for n in r.notes)


def test_skipped_drawing_statements_are_noted_and_the_plots_still_run():
    r = ts.evaluate("plot a = close; AddCloud(a, open, Color.GREEN, Color.RED); "
                    "AddChartBubble(yes, high, \"x\", Color.RED); Alert(no, \"x\");", bars(5))
    assert len(r.plots) == 1 and len(r.notes) == 3


def test_identifiers_ignore_case():
    b = bars(10)
    close_all(plot("DEF X = CLOSE; Plot y = x + Close - CLOSE[0];", b), b.close)


# ----------------------------------------------------------------------
# Refusals, with where
# ----------------------------------------------------------------------


@pytest.mark.parametrize("script, line, col, words", [
    ("plot a = close +;", 1, 17, "unexpected ';'"),
    ("def a = 1;\nplot b = MACD().Value;", 2, 10, "MACD() is a study"),
    ("plot b = RSI(14);", 1, 10, "RSI() is a thinkorswim study"),
    ("plot c = close(period = AggregationPeriod.DAY);", 1, 10, "secondary aggregation"),
    ("def s = fold i = 0 to 5 with t do t + i;\nplot p = s;", 1, 9, "fold"),
    ("script foo { plot x = 1; }", 1, 1, "script { }"),
    ("plot p = Foo(close);", 1, 10, "unknown function foo()"),
    ("plot p = nothing;", 1, 10, "unknown name 'nothing'"),
    ("def a = a + 1;\nplot p = a;", 1, 5, "same bar"),
    ("def a = CompoundValue(1, Average(a, 3), 0);\nplot p = a;", 1, 5, "function over a"),
    ("plot p = close;\np.Unknown();", 2, 3, "unknown method"),
    ("plot p = if close > open then 1;", 1, 32, "needs an else"),
    ("def x;\nplot p = 1;", 1, 5, "if-blocks"),
    ("plot a = 1;\nplot A = 2;", 2, 6, "defined twice"),
    ("input mode = {A, B};\nplot p = mode == mode.C;", 2, 18, "is not one of"),
    ("plot p = Average(close, 3, 4);", 1, 10, "takes 1 to 2"),
    ("AddOrder(OrderType.BUY_AUTO, yes);", 1, 1, "strategies"),
    ("plot p = close[-1];", 1, 15, "future"),
])
def test_scripts_outside_the_subset_fail_with_line_and_column(script, line, col, words):
    with pytest.raises(ThinkScriptError) as e:
        ts.evaluate(script, bars(20))
    assert words in e.value.message
    assert (e.value.line, e.value.col) == (line, col), str(e.value)


def test_limits():
    with pytest.raises(ThinkScriptError, match="limit"):
        ts.parse("#" * (ts.MAX_SCRIPT_CHARS + 1))
    with pytest.raises(ThinkScriptError, match="nested too deeply"):
        ts.parse("plot p = " + "(" * 200 + "1" + ")" * 200 + ";")
    with pytest.raises(ThinkScriptError, match="statements"):
        ts.parse("".join(f"def a{i} = 1;" for i in range(ts.MAX_STATEMENTS + 2)))
    with pytest.raises(ThinkScriptError, match="length"):
        ts.evaluate("plot p = Average(close, 100000);", bars(10))


@pytest.mark.parametrize("script", [
    "input n = 0;\nplot p = Average(close, 10 / n);",                  # an infinite length
    "plot p = close[1 / 0];",                                          # an infinite offset
    "input mode = {A, B};\nplot p = close;\nAddLabel(mode, \"x\");",   # text as a condition
    "input mode = {A, B};\ndef v = CompoundValue(1, if mode then v[1] else 1, 0);\nplot p = v;",
    "plot p = " + "+".join(["close"] * 300) + ";",                     # a chain too deep to walk
])
def test_scripts_that_parse_but_cannot_run_fail_as_script_errors(script):
    # Anything else would reach the endpoint as a 500 and take the chart with it.
    with pytest.raises(ThinkScriptError):
        ts.evaluate(script, bars(20))


def test_the_deepest_allowed_expressions_run():
    b = bars(20)
    close_all(plot("plot p = " + "+".join(["close"] * 199) + ";", b), b.close * 199, 1e-9)
    ladder = "plot p = " + "".join(f"if close > {i} then {i} else " for i in range(60)) + "-1;"
    assert np.isfinite(plot(ladder, b)).all()


def test_nothing_from_the_script_reaches_python():
    # Names that would mean something to Python are only unknown names here.
    for src in ("plot p = __import__;", "plot p = open.__class__;", "plot p = exec(1);"):
        with pytest.raises(ThinkScriptError):
            ts.evaluate(src, bars(5))
