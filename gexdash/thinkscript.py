"""thinkScript, the subset gexdash runs: user-defined studies on the Chart view.

A thinkorswim study pasted into gexdash is tokenized, parsed and evaluated
here -- never handed to Python's ``eval``. Everything a script can name is in
the tables below: price series, functions, constants and plot styles. A
construct outside the subset fails at once with its line and column, so a
script either runs as written or says why it cannot.

What runs
---------
* Statements: ``declare``, ``input`` (numbers, ``yes``/``no``, text, a price
  such as ``close``, an ``AverageType``, or an enum ``{default A, B}``),
  ``def`` (and the older ``rec``), ``plot``, the plot style calls
  (``SetDefaultColor``, ``SetLineWeight``, ``SetStyle``,
  ``SetPaintingStrategy``, ``Hide``, ``HideBubble``, ``HideTitle``) and
  ``AddLabel``. ``#`` starts a comment.
* Expressions: arithmetic, comparisons, ``and``/``or``/``!``/``not``,
  ``if … then … else`` (nested and ``else if``), ``x[n]``, ``crosses
  above``/``below``, enum members (``mode == mode.Fast``) and text ``+``.
* Self-reference through ``CompoundValue`` or ``x[1]``: a definition that
  depends on its own earlier values is computed bar by bar, everything else
  as whole numpy arrays.

What it refuses, by name: ``script {}``, ``fold``, ``switch``, if-blocks that
assign a ``def`` later, other studies called as functions (``MACD()``),
secondary aggregation (``close(period = …)``) and orders. Clouds, bubbles,
alerts and price colouring are skipped with a note: the plots still draw.

Semantics where thinkorswim does not say
----------------------------------------
* ``x[n]`` before the first bar is NaN.
* ``Average``, ``Sum``, ``StDev`` and ``WMA`` are NaN until their window is
  full; a NaN inside the window makes the result NaN.
* ``Highest`` and ``Lowest`` use the bars available, so they exist from the
  first bar, and skip NaNs.
* ``ExpAverage`` and ``WildersAverage`` are seeded with the first value, as
  gexdash's MACD is (it reproduces thinkorswim's MACD header exactly).
* ``HighestAll`` and ``LowestAll`` cover the bars on the chart: the window
  from ``window_start``, not the warm-up history before it.
* ``BarNumber()`` counts from the first bar fetched, warm-up included.

Every study is computed over the warm-up history the Chart view fetches and
trimmed afterwards (``technicals.py``), so recursions and averages have
converged by the first bar drawn.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

import numpy as np

MAX_SCRIPT_CHARS = 64_000
MAX_STATEMENTS = 800
MAX_DEPTH = 80          # nesting as written: brackets, unary signs
MAX_TREE_DEPTH = 200    # nesting as parsed: a chain a + b + … adds a level per operator
MAX_LOOKBACK = 5_000

NAN = float("nan")


class ThinkScriptError(Exception):
    """A script that cannot run, with where: 1-based line and column."""

    def __init__(self, message: str, line: int | None = None, col: int | None = None):
        super().__init__(message)
        self.message = message
        self.line = line
        self.col = col

    def __str__(self) -> str:
        if self.line:
            return f"line {self.line}, col {self.col}: {self.message}"
        return self.message

    def to_dict(self) -> dict:
        return {"message": self.message, "line": self.line, "col": self.col, "text": str(self)}


# ---------------------------------------------------------------- tokens

_TOKEN_RE = re.compile(
    r"""
    (?P<ws>[ \t\r\f\v]+)
  | (?P<nl>\n)
  | (?P<comment>\#[^\n]*)
  | (?P<num>(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)
  | (?P<str>"[^"\n]*")
  | (?P<id>[A-Za-z_][A-Za-z0-9_]*)
  | (?P<op>==|!=|<>|<=|>=|&&|\|\||[-+*/<>=!\[\](){},;.%])
    """,
    re.X,
)

_KEYWORDS = {"if", "then", "else", "and", "or", "not", "crosses", "above", "below"}


@dataclass(slots=True)
class Tok:
    kind: str      # num | str | id | op | eof
    value: str
    line: int
    col: int


def tokenize(source: str) -> list[Tok]:
    toks: list[Tok] = []
    line, line_start, pos = 1, 0, 0
    while pos < len(source):
        m = _TOKEN_RE.match(source, pos)
        if not m:
            raise ThinkScriptError(f"unexpected character {source[pos]!r}", line, pos - line_start + 1)
        kind = m.lastgroup
        text = m.group()
        if kind == "nl":
            line += 1
            line_start = m.end()
        elif kind not in ("ws", "comment"):
            toks.append(Tok(kind, text, line, pos - line_start + 1))
        pos = m.end()
    toks.append(Tok("eof", "", line, pos - line_start + 1))
    return toks


# ---------------------------------------------------------------- AST


class Node:
    __slots__ = ("line", "col")


class Num(Node):
    __slots__ = ("value", "boolean")

    def __init__(self, value: float, line: int, col: int, boolean: bool = False):
        self.value, self.line, self.col, self.boolean = value, line, col, boolean


class Str(Node):
    __slots__ = ("value",)

    def __init__(self, value: str, line: int, col: int):
        self.value, self.line, self.col = value, line, col


class Name(Node):
    """A bare or dotted name: ``close``, ``Color.RED``, ``mode.Fast``."""
    __slots__ = ("parts",)

    def __init__(self, parts: list[str], line: int, col: int):
        self.parts, self.line, self.col = parts, line, col

    @property
    def text(self) -> str:
        return ".".join(self.parts)


class Call(Node):
    __slots__ = ("name", "args")

    def __init__(self, name: str, args: list[Node], line: int, col: int):
        self.name, self.args, self.line, self.col = name, args, line, col


class Index(Node):
    __slots__ = ("expr", "offset")

    def __init__(self, expr: Node, offset: Node, line: int, col: int):
        self.expr, self.offset, self.line, self.col = expr, offset, line, col


class Unary(Node):
    __slots__ = ("op", "expr")

    def __init__(self, op: str, expr: Node, line: int, col: int):
        self.op, self.expr, self.line, self.col = op, expr, line, col


class Bin(Node):
    __slots__ = ("op", "left", "right")

    def __init__(self, op: str, left: Node, right: Node, line: int, col: int):
        self.op, self.left, self.right, self.line, self.col = op, left, right, line, col


class IfExpr(Node):
    __slots__ = ("cond", "then", "other")

    def __init__(self, cond: Node, then: Node, other: Node, line: int, col: int):
        self.cond, self.then, self.other, self.line, self.col = cond, then, other, line, col


@dataclass
class InputSpec:
    name: str              # as written
    kind: str              # number | boolean | text | price | enum | averagetype
    default: object
    options: list[str] = field(default_factory=list)
    line: int = 0
    col: int = 0

    def to_dict(self) -> dict:
        d = {"name": self.name, "type": self.kind, "default": self.default}
        if self.options:
            d["options"] = self.options
        return d


@dataclass
class PlotStyle:
    color: str | None = None
    weight: int = 1
    #: line | dashes | histogram | points | arrow_up | arrow_down (at the value) |
    #: bool_arrow_up | bool_arrow_down | bool_points (at the bar, where the value is true)
    style: str = "line"
    hidden: bool = False


@dataclass
class Script:
    source: str
    declares: set[str]
    inputs: dict[str, InputSpec]          # by lower-cased name, in order
    defs: dict[str, tuple[str, Node, bool]]   # lower name -> (written name, expr, is_plot)
    plot_order: list[str]
    styles: dict[str, PlotStyle]
    labels: list[tuple[list[Node], int, int]]
    notes: list[str]
    #: Where each def or plot is named, for errors about the definition as a whole.
    positions: dict[str, tuple[int, int]] = field(default_factory=dict)

    @property
    def lower(self) -> bool:
        return "lower" in self.declares or "on_volume" in self.declares

    def summary(self) -> dict:
        """What the UI needs before anything is evaluated."""
        return {
            "lower": self.lower,
            "inputs": [s.to_dict() for s in self.inputs.values()],
            "plots": [self.defs[k][0] for k in self.plot_order],
            "notes": list(self.notes),
        }


# ---------------------------------------------------------------- tables

PRICE_NAMES = {"open", "high", "low", "close", "volume", "hl2", "hlc3", "ohlc4"}

#: Milliseconds, as thinkorswim's AggregationPeriod constants are.
_MIN = 60_000
AGGREGATION = {
    "min": _MIN, "two_min": 2 * _MIN, "three_min": 3 * _MIN, "four_min": 4 * _MIN,
    "five_min": 5 * _MIN, "ten_min": 10 * _MIN, "fifteen_min": 15 * _MIN,
    "twenty_min": 20 * _MIN, "thirty_min": 30 * _MIN, "hour": 60 * _MIN,
    "two_hours": 120 * _MIN, "four_hours": 240 * _MIN, "day": 1440 * _MIN,
    "two_days": 2 * 1440 * _MIN, "three_days": 3 * 1440 * _MIN, "four_days": 4 * 1440 * _MIN,
    "week": 7 * 1440 * _MIN, "month": 30 * 1440 * _MIN, "opt_exp": 30 * 1440 * _MIN,
    "quarter": 91 * 1440 * _MIN, "year": 365 * 1440 * _MIN,
}

COLORS = {
    "black": "#000000", "white": "#ffffff", "red": "#ff3333", "green": "#22c55e",
    "blue": "#3b82f6", "yellow": "#facc15", "cyan": "#22d3ee", "magenta": "#e040fb",
    "orange": "#ff9800", "pink": "#ff80ab", "gray": "#9e9e9e", "dark_gray": "#616161",
    "light_gray": "#cfcfcf", "dark_red": "#b71c1c", "dark_green": "#1b7f3b",
    "dark_orange": "#e65100", "light_red": "#ff8a80", "light_green": "#9be7a7",
    "light_orange": "#ffcc80", "lime": "#a3e635", "plum": "#a96fa9", "violet": "#8b5cf6",
    "uptick": "#22c55e", "downtick": "#ff3333", "current": "#9e9e9e", "dark_blue": "#1e3a8a",
    "light_blue": "#93c5fd",
}
_GETCOLOR = ["#e040fb", "#22d3ee", "#ff80ab", "#9e9e9e", "#ff9800",
             "#ff3333", "#22c55e", "#616161", "#facc15", "#ffffff"]

CURVES = {"firm": "line", "short_dash": "dashes", "medium_dash": "dashes", "long_dash": "dashes",
          "points": "points"}
STRATEGIES = {
    "line": "line", "dashes": "dashes", "histogram": "histogram", "squared_histogram": "histogram",
    "points": "points", "line_vs_points": "points", "squares": "points", "triangles": "points",
    "line_vs_squares": "points", "line_vs_triangles": "points",
    "arrow_up": "arrow_up", "arrow_down": "arrow_down",
    "boolean_arrow_up": "bool_arrow_up", "boolean_arrow_down": "bool_arrow_down",
    "boolean_points": "bool_points", "values_above": "line", "values_below": "line",
}
AVERAGE_TYPES = ["simple", "exponential", "weighted", "wilders", "hull"]
FUNDAMENTAL = {"open": "open", "high": "high", "low": "low", "close": "close", "volume": "volume",
               "hl2": "hl2", "hlc3": "hlc3", "ohlc4": "ohlc4"}
CROSSING = {"above": "above", "below": "below", "any": "any"}

_STYLE_METHODS = {"setdefaultcolor", "setlineweight", "setstyle", "setpaintingstrategy", "hide",
                  "hidebubble", "hidetitle", "assignvaluecolor", "definecolor", "sethiding",
                  "assignnormgradientcolor", "assignbubblecolor"}
_SKIPPED_STATEMENTS = {
    "addcloud": "AddCloud (clouds are not drawn)",
    "addchartbubble": "AddChartBubble (bubbles are not drawn)",
    "addverticalline": "AddVerticalLine (vertical lines are not drawn)",
    "alert": "Alert (gexdash does not raise alerts)",
    "assignpricecolor": "AssignPriceColor (candles keep their colours)",
    "assignbackgroundcolor": "AssignBackgroundColor",
}
_REFUSED = {
    "script": "script { } blocks are not supported; write the formula out inline",
    "switch": "switch is not supported; use if … then … else",
    "fold": "fold loops are not supported",
    "addorder": "AddOrder: gexdash runs studies, not strategies",
    "reference": "references to other studies are not supported; write the formula out",
}
#: Built-in thinkorswim studies people call as functions. Named so the error
#: says what to do, rather than "unknown function".
_STUDIES = {
    "macd", "rsi", "rsiwilder", "stochasticslow", "stochasticfull", "bollingerbands", "atr",
    "averagetruerange", "simplemovingavg", "movavgexponential", "adx", "dmi", "vwap", "cci",
    "keltnerchannels", "ichimoku", "momentum", "rateofchange", "parabolicsar", "williamsr",
}

# name -> (min args, max args); kinds are decided in the evaluator.
FUNCTIONS = {
    # element-wise
    "absvalue": (1, 1), "sqrt": (1, 1), "exp": (1, 1), "log": (1, 1), "lg": (1, 1),
    "power": (2, 2), "round": (1, 2), "rounddown": (1, 2), "roundup": (1, 2),
    "floor": (1, 1), "ceil": (1, 1), "sign": (1, 1), "max": (2, 2), "min": (2, 2),
    "isnan": (1, 1), "sin": (1, 1), "cos": (1, 1), "tan": (1, 1), "asin": (1, 1),
    "acos": (1, 1), "atan": (1, 1), "if": (3, 3), "between": (3, 3),
    "compoundvalue": (3, 3),
    # series
    "average": (1, 2), "expaverage": (1, 2), "wildersaverage": (1, 2), "wma": (1, 2),
    "movingaverage": (2, 3), "highest": (1, 2), "lowest": (1, 2), "sum": (1, 2),
    "stdev": (1, 2), "truerange": (3, 3), "getvalue": (2, 2), "totalsum": (1, 1),
    "crosses": (2, 3),
    # whole chart
    "highestall": (1, 1), "lowestall": (1, 1),
    # context
    "barnumber": (0, 0), "getaggregationperiod": (0, 0),
    # colours and text
    "createcolor": (3, 3), "getcolor": (1, 1), "concat": (2, 2), "astext": (1, 2),
    "asdollars": (1, 1), "aspercent": (1, 1), "asprice": (1, 1),
}
_SERIES_FUNCS = {"average", "expaverage", "wildersaverage", "wma", "movingaverage", "highest",
                 "lowest", "sum", "stdev", "truerange", "getvalue", "totalsum", "crosses",
                 "highestall", "lowestall"}
_DEFAULT_LENGTH = {"average": 12, "expaverage": 12, "wildersaverage": 12, "wma": 9,
                   "highest": 12, "lowest": 12, "sum": 12, "stdev": 12, "movingaverage": 12}


# ---------------------------------------------------------------- parser


class Parser:
    def __init__(self, source: str):
        if len(source) > MAX_SCRIPT_CHARS:
            raise ThinkScriptError(f"script is {len(source):,} characters; the limit is {MAX_SCRIPT_CHARS:,}")
        self.toks = tokenize(source)
        self.pos = 0
        self.depth = 0

    # -- helpers
    def peek(self, k: int = 0) -> Tok:
        return self.toks[min(self.pos + k, len(self.toks) - 1)]

    def next(self) -> Tok:
        t = self.toks[self.pos]
        self.pos = min(self.pos + 1, len(self.toks) - 1)
        return t

    def at_op(self, *ops: str) -> bool:
        t = self.peek()
        return t.kind == "op" and t.value in ops

    def at_kw(self, *words: str) -> bool:
        t = self.peek()
        return t.kind == "id" and t.value.lower() in words

    def expect_op(self, op: str) -> Tok:
        t = self.next()
        if t.kind != "op" or t.value != op:
            raise ThinkScriptError(f"expected {op!r}, found {t.value or 'end of script'!r}", t.line, t.col)
        return t

    def expect_kw(self, word: str) -> Tok:
        t = self.next()
        if t.kind != "id" or t.value.lower() != word:
            raise ThinkScriptError(f"expected {word!r}, found {t.value or 'end of script'!r}", t.line, t.col)
        return t

    def expect_id(self, what: str = "a name") -> Tok:
        t = self.next()
        if t.kind != "id" or t.value.lower() in _KEYWORDS:
            raise ThinkScriptError(f"expected {what}, found {t.value or 'end of script'!r}", t.line, t.col)
        return t

    # -- statements
    def parse(self) -> list[tuple]:
        stmts: list[tuple] = []
        while self.peek().kind != "eof":
            if self.at_op(";"):
                self.next()
                continue
            stmts.append(self.statement())
            if len(stmts) > MAX_STATEMENTS:
                t = self.peek()
                raise ThinkScriptError(f"more than {MAX_STATEMENTS} statements", t.line, t.col)
        return stmts

    def end(self) -> None:
        t = self.peek()
        if t.kind == "op" and t.value == ";":
            self.next()
            return
        raise ThinkScriptError(f"expected ';', found {t.value or 'end of script'!r}", t.line, t.col)

    def statement(self) -> tuple:
        t = self.peek()
        if t.kind != "id":
            raise ThinkScriptError(f"unexpected {t.value!r} at the start of a statement", t.line, t.col)
        kw = t.value.lower()
        if kw in _REFUSED:
            raise ThinkScriptError(_REFUSED[kw], t.line, t.col)
        if kw == "if":
            raise ThinkScriptError(
                "if-blocks that assign values are not supported; write "
                "def x = if … then … else …;", t.line, t.col)
        if kw == "declare":
            self.next()
            name = self.expect_id("a declaration").value.lower()
            self.end()
            return ("declare", name, t.line, t.col)
        if kw == "input":
            self.next()
            name = self.expect_id("an input name")
            self.expect_op("=")
            if self.at_op("{"):
                self.next()
                options: list[str] = []
                default = None
                while True:
                    is_default = False
                    if self.at_kw("default"):
                        self.next()
                        is_default = True
                    o = self.next()
                    if o.kind == "str":
                        label = o.value[1:-1]
                    elif o.kind == "id":
                        label = o.value
                    else:
                        raise ThinkScriptError("expected an enum value", o.line, o.col)
                    if label.lower() in (x.lower() for x in options):
                        raise ThinkScriptError(f"{label!r} is listed twice", o.line, o.col)
                    options.append(label)
                    if is_default:
                        default = label
                    if self.at_op(","):
                        self.next()
                        continue
                    self.expect_op("}")
                    break
                self.end()
                return ("input_enum", name, options, default or options[0])
            expr = self.expr()
            self.end()
            return ("input", name, expr)
        if kw in ("def", "rec", "plot"):
            self.next()
            name = self.expect_id("a name")
            if self.at_op(";"):
                raise ThinkScriptError(
                    f"'{kw} {name.value};' followed by assignments in if-blocks is not supported; "
                    f"write {kw} {name.value} = if … then … else …;", name.line, name.col)
            self.expect_op("=")
            expr = self.expr()
            self.end()
            return ("plot" if kw == "plot" else "def", name, expr)
        if kw == "addlabel":
            self.next()
            args = self.call_args()
            self.end()
            return ("label", args, t.line, t.col)
        if kw in _SKIPPED_STATEMENTS:
            self.next()
            if self.at_op("("):
                self.call_args()
            self.end()
            return ("skipped", _SKIPPED_STATEMENTS[kw], t.line, t.col)
        # Target.Method(args);
        if self.peek(1).kind == "op" and self.peek(1).value == ".":
            target = self.next()
            self.next()
            method = self.expect_id("a method")
            args = self.call_args() if self.at_op("(") else []
            self.end()
            return ("method", target, method, args)
        raise ThinkScriptError(f"unknown statement {t.value!r}", t.line, t.col)

    def call_args(self) -> list[Node]:
        self.expect_op("(")
        args: list[Node] = []
        if self.at_op(")"):
            self.next()
            return args
        while True:
            # Named arguments (close(period = …), Average(length = 5)) are
            # how secondary aggregation and study calls are written.
            if self.peek().kind == "id" and self.peek(1).kind == "op" and self.peek(1).value == "=":
                t = self.peek()
                if t.value.lower() in ("period", "symbol", "pricetype"):
                    raise ThinkScriptError("secondary aggregation and other symbols are not supported",
                                           t.line, t.col)
                raise ThinkScriptError(f"named arguments ({t.value} = …) are not supported; "
                                       "pass values in order", t.line, t.col)
            args.append(self.expr())
            if self.at_op(","):
                self.next()
                continue
            self.expect_op(")")
            return args

    # -- expressions
    def expr(self) -> Node:
        self.depth += 1
        if self.depth > MAX_DEPTH:
            t = self.peek()
            raise ThinkScriptError("expression nested too deeply", t.line, t.col)
        try:
            return self.or_expr()
        finally:
            self.depth -= 1

    def or_expr(self) -> Node:
        left = self.and_expr()
        while self.at_kw("or") or self.at_op("||"):
            t = self.next()
            left = Bin("or", left, self.and_expr(), t.line, t.col)
        return left

    def and_expr(self) -> Node:
        left = self.not_expr()
        while self.at_kw("and") or self.at_op("&&"):
            t = self.next()
            left = Bin("and", left, self.not_expr(), t.line, t.col)
        return left

    def not_expr(self) -> Node:
        if self.at_kw("not"):
            t = self.next()
            return Unary("!", self.not_expr(), t.line, t.col)
        return self.cmp_expr()

    def cmp_expr(self) -> Node:
        left = self.add_expr()
        if self.at_op("==", "!=", "<>", "<", ">", "<=", ">=", "="):
            t = self.next()
            op = {"<>": "!=", "=": "=="}.get(t.value, t.value)
            return Bin(op, left, self.add_expr(), t.line, t.col)
        if self.at_kw("crosses"):
            t = self.next()
            direction = "any"
            if self.at_kw("above", "below"):
                direction = self.next().value.lower()
            return Bin(f"crosses_{direction}", left, self.add_expr(), t.line, t.col)
        return left

    def add_expr(self) -> Node:
        left = self.mul_expr()
        while self.at_op("+", "-"):
            t = self.next()
            left = Bin(t.value, left, self.mul_expr(), t.line, t.col)
        return left

    def mul_expr(self) -> Node:
        left = self.unary()
        while self.at_op("*", "/", "%"):
            t = self.next()
            left = Bin(t.value, left, self.unary(), t.line, t.col)
        return left

    def unary(self) -> Node:
        if self.at_op("-", "+", "!"):
            t = self.next()
            self.depth += 1
            if self.depth > MAX_DEPTH:
                raise ThinkScriptError("expression nested too deeply", t.line, t.col)
            try:
                inner = self.unary()
            finally:
                self.depth -= 1
            return inner if t.value == "+" else Unary(t.value, inner, t.line, t.col)
        return self.postfix()

    def postfix(self) -> Node:
        node = self.primary()
        while self.at_op("["):
            t = self.next()
            off = self.expr()
            self.expect_op("]")
            node = Index(node, off, t.line, t.col)
        return node

    def primary(self) -> Node:
        t = self.peek()
        if t.kind == "num":
            self.next()
            return Num(float(t.value), t.line, t.col)
        if t.kind == "str":
            self.next()
            return Str(t.value[1:-1], t.line, t.col)
        if t.kind == "op" and t.value == "(":
            self.next()
            e = self.expr()
            self.expect_op(")")
            return e
        if t.kind == "id":
            kw = t.value.lower()
            if kw == "if":
                return self.if_expr()
            if kw in ("fold", "switch", "script", "reference"):
                raise ThinkScriptError(_REFUSED[kw], t.line, t.col)
            # "crosses" is an operator, and Crosses(a, b, direction) a function.
            call = self.peek(1).kind == "op" and self.peek(1).value == "("
            if kw in _KEYWORDS and not (kw == "crosses" and call):
                raise ThinkScriptError(f"unexpected {t.value!r}", t.line, t.col)
            self.next()
            if kw in ("yes", "true"):
                return Num(1.0, t.line, t.col, boolean=True)
            if kw in ("no", "false"):
                return Num(0.0, t.line, t.col, boolean=True)
            parts = [t.value]
            while self.at_op(".") and self.peek(1).kind == "id":
                self.next()
                parts.append(self.next().value)
            if self.at_op("("):
                if len(parts) > 1:
                    raise ThinkScriptError(f"{'.'.join(parts)}() is not supported", t.line, t.col)
                if kw in PRICE_NAMES:
                    raise ThinkScriptError("secondary aggregation and other symbols "
                                           f"({t.value}(…)) are not supported", t.line, t.col)
                args = self.call_args()
                # MACD()."Value" and RSI().Diff: a study called as a function.
                if self.at_op("."):
                    raise ThinkScriptError(f"{t.value}() is a study; calling studies is not supported, "
                                           "write the formula out", t.line, t.col)
                return Call(kw, args, t.line, t.col)
            return Name(parts, t.line, t.col)
        raise ThinkScriptError(f"unexpected {t.value or 'end of script'!r}", t.line, t.col)

    def if_expr(self) -> Node:
        t = self.expect_kw("if")
        cond = self.expr()
        self.expect_kw("then")
        then = self.expr()
        if not self.at_kw("else"):
            u = self.peek()
            raise ThinkScriptError("if … then … needs an else", u.line, u.col)
        self.next()
        other = self.expr()
        return IfExpr(cond, then, other, t.line, t.col)


# ---------------------------------------------------------------- analysis


def parse(source: str) -> Script:
    """Parse and check a script. Raises ThinkScriptError with a location."""
    try:
        return _parse(source)
    except RecursionError:
        raise ThinkScriptError("the script is nested too deeply") from None


def _tree_depth(node: Node) -> int:
    """Depth of an expression tree, without recursing: a long chain such as
    1 + 1 + … parses in a loop but nests one level per operator."""
    deepest, stack = 0, [(node, 1)]
    while stack:
        n, d = stack.pop()
        deepest = max(deepest, d)
        children = []
        if isinstance(n, Call):
            children = n.args
        elif isinstance(n, Index):
            children = [n.expr, n.offset]
        elif isinstance(n, Unary):
            children = [n.expr]
        elif isinstance(n, Bin):
            children = [n.left, n.right]
        elif isinstance(n, IfExpr):
            children = [n.cond, n.then, n.other]
        stack.extend((c, d + 1) for c in children)
    return deepest


def _parse(source: str) -> Script:
    stmts = Parser(source).parse()
    declares: set[str] = set()
    inputs: dict[str, InputSpec] = {}
    defs: dict[str, tuple[str, Node, bool]] = {}
    plot_order: list[str] = []
    labels: list[tuple[list[Node], int, int]] = []
    methods: list[tuple] = []
    notes: list[str] = []
    positions: dict[str, tuple[int, int]] = {}

    def claim(tok: Tok) -> str:
        key = tok.value.lower()
        if key in PRICE_NAMES or key in _KEYWORDS or key in ("yes", "no", "true", "false"):
            raise ThinkScriptError(f"{tok.value!r} is a reserved name", tok.line, tok.col)
        if key in defs or key in inputs:
            raise ThinkScriptError(f"{tok.value!r} is defined twice", tok.line, tok.col)
        return key

    for st in stmts:
        kind = st[0]
        if kind == "declare":
            declares.add(st[1])
        elif kind == "input_enum":
            _, tok, options, default = st
            inputs[claim(tok)] = InputSpec(tok.value, "enum", default, options, tok.line, tok.col)
        elif kind == "input":
            _, tok, expr = st
            inputs[claim(tok)] = _input_spec(tok, expr)
        elif kind in ("def", "plot"):
            _, tok, expr = st
            key = claim(tok)
            defs[key] = (tok.value, expr, kind == "plot")
            positions[key] = (tok.line, tok.col)
            if kind == "plot":
                plot_order.append(key)
        elif kind == "label":
            labels.append((st[1], st[2], st[3]))
        elif kind == "method":
            methods.append(st)
        elif kind == "skipped":
            notes.append(f"line {st[2]}: {st[1]} is skipped.")

    script = Script(source, declares, inputs, defs, plot_order,
                    {k: PlotStyle() for k in plot_order}, labels, notes, positions)
    for _, target, method, args in methods:
        _apply_method(script, target, method, args)

    # Every name and call must resolve, and definitions must not loop on the
    # same bar; found here so a broken script is refused when it is saved.
    for key, (written, expr, _) in defs.items():
        if _tree_depth(expr) > MAX_TREE_DEPTH:
            raise ThinkScriptError(f"the expression for {written} is nested too deeply "
                                   f"(over {MAX_TREE_DEPTH} levels); split it into defs", *positions[key])
        for node in _walk(expr):
            _check_node(script, node)
    for args, line, col in labels:
        if not 1 <= len(args) <= 3:
            raise ThinkScriptError("AddLabel takes (visible, text[, color])", line, col)
        for a in args:
            if _tree_depth(a) > MAX_TREE_DEPTH:
                raise ThinkScriptError("AddLabel's expression is nested too deeply", line, col)
            for node in _walk(a):
                _check_node(script, node)
    _order(script)
    if not plot_order:
        notes.append("The script has no plot statements, so nothing is drawn.")
    return script


def _input_spec(tok: Tok, expr: Node) -> InputSpec:
    neg = False
    node = expr
    if isinstance(node, Unary) and node.op == "-" and isinstance(node.expr, Num):
        neg, node = True, node.expr
    if isinstance(node, Num):
        if node.boolean:
            return InputSpec(tok.value, "boolean", bool(node.value), [], tok.line, tok.col)
        v = -node.value if neg else node.value
        return InputSpec(tok.value, "number", int(v) if v == int(v) else v, [], tok.line, tok.col)
    if isinstance(node, Str):
        return InputSpec(tok.value, "text", node.value, [], tok.line, tok.col)
    if isinstance(node, Name):
        p = [x.lower() for x in node.parts]
        if len(p) == 1 and p[0] in PRICE_NAMES:
            return InputSpec(tok.value, "price", p[0], sorted(PRICE_NAMES), tok.line, tok.col)
        if len(p) == 2 and p[0] == "fundamentaltype" and p[1] in FUNDAMENTAL:
            return InputSpec(tok.value, "price", FUNDAMENTAL[p[1]], sorted(PRICE_NAMES), tok.line, tok.col)
        if len(p) == 2 and p[0] == "averagetype" and p[1] in AVERAGE_TYPES:
            return InputSpec(tok.value, "averagetype", p[1].upper(),
                             [a.upper() for a in AVERAGE_TYPES], tok.line, tok.col)
    raise ThinkScriptError(f"input {tok.value}: the default must be a number, yes/no, text, a price "
                           "(close), an AverageType or {enum, values}", tok.line, tok.col)


def _walk(node: Node):
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        if isinstance(n, Call):
            stack.extend(n.args)
        elif isinstance(n, Index):
            stack.extend((n.expr, n.offset))
        elif isinstance(n, Unary):
            stack.append(n.expr)
        elif isinstance(n, Bin):
            stack.extend((n.left, n.right))
        elif isinstance(n, IfExpr):
            stack.extend((n.cond, n.then, n.other))


def _check_node(script: Script, node: Node) -> None:
    if isinstance(node, Name):
        _resolve_name(script, node)          # raises if unknown
    elif isinstance(node, Call):
        if node.name in _STUDIES:
            raise ThinkScriptError(f"{node.name.upper()}() is a thinkorswim study; calling studies is "
                                   "not supported, write the formula out", node.line, node.col)
        if node.name not in FUNCTIONS:
            raise ThinkScriptError(f"unknown function {node.name}()", node.line, node.col)
        lo, hi = FUNCTIONS[node.name]
        if not lo <= len(node.args) <= hi:
            want = str(lo) if lo == hi else f"{lo} to {hi}"
            raise ThinkScriptError(f"{node.name}() takes {want} argument(s), got {len(node.args)}",
                                   node.line, node.col)


def _resolve_name(script: Script, node: Name) -> tuple[str, object]:
    """('def', key) | ('input', key) | ('price', name) | ('const', value)."""
    p = [x.lower() for x in node.parts]
    if len(p) == 1:
        k = p[0]
        if k in script.defs:
            return ("def", k)
        if k in script.inputs:
            return ("input", k)
        if k in PRICE_NAMES:
            return ("price", k)
        raise ThinkScriptError(f"unknown name {node.parts[0]!r}", node.line, node.col)
    if len(p) == 2:
        ns, member = p
        if ns in script.inputs and script.inputs[ns].kind == "enum":
            opts = [o.lower() for o in script.inputs[ns].options]
            if member not in opts:
                raise ThinkScriptError(f"{node.text}: {node.parts[1]!r} is not one of "
                                       f"{', '.join(script.inputs[ns].options)}", node.line, node.col)
            return ("const", member)
        if ns == "double":
            if member == "nan":
                return ("const", NAN)
            if member == "positive_infinity":
                return ("const", math.inf)
            if member == "negative_infinity":
                return ("const", -math.inf)
        if ns == "aggregationperiod" and member in AGGREGATION:
            return ("const", float(AGGREGATION[member]))
        if ns == "averagetype" and member in AVERAGE_TYPES:
            return ("const", member)
        if ns == "color" and member in COLORS:
            return ("const", COLORS[member])
        if ns == "curve" and member in CURVES:
            return ("const", "curve:" + member)
        if ns == "paintingstrategy" and member in STRATEGIES:
            return ("const", "strategy:" + member)
        if ns == "fundamentaltype" and member in FUNDAMENTAL:
            return ("price", FUNDAMENTAL[member])
        if ns == "crossingdirection" and member in CROSSING:
            return ("const", "cross:" + member)
    raise ThinkScriptError(f"unknown name {node.text!r}", node.line, node.col)


def _const(script: Script, node: Node):
    """A style argument: evaluated without any bars."""
    if isinstance(node, Num):
        return node.value
    if isinstance(node, Str):
        return node.value
    if isinstance(node, Name):
        kind, v = _resolve_name(script, node)
        if kind == "const":
            return v
        if kind == "input":
            return script.inputs[v].default
    if isinstance(node, Call) and node.name in ("createcolor", "getcolor"):
        vals = [_const(script, a) for a in node.args]
        if not all(isinstance(v, (int, float)) for v in vals):
            raise ThinkScriptError(f"{node.name}() needs numbers", node.line, node.col)
        if node.name == "getcolor":
            return _GETCOLOR[int(vals[0]) % len(_GETCOLOR)]
        r, g, b = (max(0, min(255, int(v))) for v in vals)
        return f"#{r:02x}{g:02x}{b:02x}"
    raise ThinkScriptError("expected a constant here (a colour, style or number)", node.line, node.col)


def _apply_method(script: Script, target: Tok, method: Tok, args: list[Node]) -> None:
    key = target.value.lower()
    m = method.value.lower()
    if m not in _STYLE_METHODS:
        raise ThinkScriptError(f"unknown method {target.value}.{method.value}()", method.line, method.col)
    if key not in script.styles:
        if key in script.defs:
            raise ThinkScriptError(f"{target.value} is a def, not a plot", target.line, target.col)
        raise ThinkScriptError(f"unknown plot {target.value!r}", target.line, target.col)
    style = script.styles[key]
    if m == "setdefaultcolor":
        v = _const(script, args[0]) if args else None
        if not (isinstance(v, str) and v.startswith("#")):
            raise ThinkScriptError("SetDefaultColor needs a colour", method.line, method.col)
        style.color = v
    elif m == "setlineweight":
        v = _const(script, args[0]) if args else None
        if not isinstance(v, (int, float)):
            raise ThinkScriptError("SetLineWeight needs a number", method.line, method.col)
        style.weight = max(1, min(5, int(v)))
    elif m == "setstyle":
        v = _const(script, args[0]) if args else None
        if not (isinstance(v, str) and v.startswith("curve:")):
            raise ThinkScriptError("SetStyle needs a Curve constant", method.line, method.col)
        style.style = CURVES[v[6:]] if style.style in ("line", "dashes", "points") else style.style
    elif m == "setpaintingstrategy":
        v = _const(script, args[0]) if args else None
        if not (isinstance(v, str) and v.startswith("strategy:")):
            raise ThinkScriptError("SetPaintingStrategy needs a PaintingStrategy constant",
                                   method.line, method.col)
        style.style = STRATEGIES[v[9:]]
    elif m == "hide":
        style.hidden = True
    elif m in ("assignvaluecolor", "assignnormgradientcolor", "sethiding"):
        script.notes.append(f"line {method.line}: {target.value}.{method.value}() is skipped; "
                            "the plot keeps its default colour and stays visible.")
    # hidebubble, hidetitle, definecolor, assignbubblecolor: nothing to draw


def _refs(script: Script, node: Node, lagged: bool = False, out=None) -> list[tuple[str, bool, bool]]:
    """(def key, lagged, inside a series function) for each reference."""
    if out is None:
        out = []
    _refs_into(script, node, lagged, False, out)
    return out


def _refs_into(script: Script, node: Node, lagged: bool, in_series: bool, out: list) -> None:
    if isinstance(node, Name):
        kind, v = _resolve_name(script, node)
        if kind == "def":
            out.append((v, lagged, in_series))
    elif isinstance(node, Index):
        off = node.offset
        positive = isinstance(off, Num) and off.value >= 1
        _refs_into(script, node.expr, lagged or positive, in_series, out)
        _refs_into(script, off, False, in_series, out)
    elif isinstance(node, Call):
        series = node.name in _SERIES_FUNCS
        for a in node.args:
            _refs_into(script, a, lagged, in_series or series, out)
    elif isinstance(node, Unary):
        _refs_into(script, node.expr, lagged, in_series, out)
    elif isinstance(node, Bin):
        series = in_series or node.op.startswith("crosses_")
        _refs_into(script, node.left, lagged, series, out)
        _refs_into(script, node.right, lagged, series, out)
    elif isinstance(node, IfExpr):
        for n in (node.cond, node.then, node.other):
            _refs_into(script, n, lagged, in_series, out)


def _order(script: Script) -> list[list[str]]:
    """Definitions grouped into evaluation steps, dependencies first.

    A group of one with no self-reference is computed as an array; a group
    that reaches itself (``v = … v[1] …``, or two defs that feed each other a
    bar later) is computed bar by bar, its members in an order where every
    same-bar reference points at a member already computed on that bar.
    """
    keys = list(script.defs)
    edges = {k: _refs(script, script.defs[k][1]) for k in keys}
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on: set[str] = set()
    stack: list[str] = []
    groups: list[list[str]] = []
    counter = [0]

    def strong(v: str) -> None:            # Tarjan, iterative over a small graph
        work = [(v, iter([w for w, _, _ in edges[v]]))]
        index[v] = low[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on.add(v)
        while work:
            node, it = work[-1]
            advanced = False
            for w in it:
                if w not in index:
                    index[w] = low[w] = counter[0]
                    counter[0] += 1
                    stack.append(w)
                    on.add(w)
                    work.append((w, iter([x for x, _, _ in edges[w]])))
                    advanced = True
                    break
                if w in on:
                    low[node] = min(low[node], index[w])
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index[node]:
                group = []
                while True:
                    w = stack.pop()
                    on.discard(w)
                    group.append(w)
                    if w == node:
                        break
                groups.append(group)

    for k in keys:
        if k not in index:
            strong(k)

    ordered: list[list[str]] = []
    for group in groups:                      # Tarjan emits dependencies first
        members = set(group)
        recursive = len(group) > 1 or any(w == group[0] for w, _, _ in edges[group[0]])
        if not recursive:
            ordered.append(group)
            continue
        for k in group:
            for w, lagged, in_series in edges[k]:
                if w in members and in_series:
                    raise ThinkScriptError(
                        f"{script.defs[k][0]} uses a function over {script.defs[w][0]}, which depends "
                        "on its own earlier values; only plain arithmetic, CompoundValue and "
                        "x[n] may refer back to a recursive value", *script.positions[k])
        # same-bar edges inside the group must be acyclic
        same = {k: {w for w, lagged, _ in edges[k] if w in members and not lagged} for k in group}
        done: list[str] = []
        pending = sorted(group, key=keys.index)
        while pending:
            ready = [k for k in pending if same[k] <= set(done)]
            if not ready:
                k = pending[0]
                raise ThinkScriptError(
                    f"{script.defs[k][0]} is defined in terms of itself on the same bar; "
                    "refer to an earlier bar with [1] or CompoundValue", *script.positions[k])
            done.append(ready[0])
            pending.remove(ready[0])
        ordered.append(done)
    return ordered


# ---------------------------------------------------------------- evaluation


@dataclass
class Bars:
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray
    aggregation_ms: int = 86_400_000
    window_start: int = 0         # first bar on the chart; HighestAll/LowestAll start here


@dataclass
class Result:
    lower: bool
    plots: list[dict]
    labels: list[dict]
    inputs: list[dict]
    notes: list[str]


def _truth(v):
    if isinstance(v, np.ndarray):
        return np.nan_to_num(v, nan=0.0) != 0
    if isinstance(v, str):
        raise ThinkScriptError(f"text ({v!r}) used as a condition")
    return bool(v == v and v != 0)


def _fmt_number(v: float) -> str:
    if v != v:
        return "N/A"
    if math.isinf(v):
        return "∞" if v > 0 else "-∞"
    if v == int(v) and abs(v) < 1e15:
        return str(int(v))
    s = f"{v:.4f}".rstrip("0").rstrip(".")
    return s


def _shift(x, k: int, n: int):
    if not isinstance(x, np.ndarray) or k == 0:
        return x
    out = np.full(n, NAN)
    if k < n:
        out[k:] = x[: n - k]
    return out


def _full(x, n: int) -> np.ndarray:
    if isinstance(x, np.ndarray):
        return x
    return np.full(n, float(x))


def _rolling_mean(x: np.ndarray, length: int) -> np.ndarray:
    n = len(x)
    out = np.full(n, NAN)
    if length < 1 or n < length:
        return out
    finite = np.isfinite(x)
    vals = np.where(finite, x, 0.0)
    cs = np.concatenate(([0.0], np.cumsum(vals)))
    cnt = np.concatenate(([0], np.cumsum(finite)))
    s = cs[length:] - cs[:-length]
    c = cnt[length:] - cnt[:-length]
    out[length - 1:] = np.where(c == length, s / length, NAN)
    return out


def _rolling_sum(x: np.ndarray, length: int) -> np.ndarray:
    m = _rolling_mean(x, length)
    return m * length


def _rolling_std(x: np.ndarray, length: int) -> np.ndarray:
    m = _rolling_mean(x, length)
    m2 = _rolling_mean(x * x, length)
    return np.sqrt(np.maximum(m2 - m * m, 0.0))


def _rolling_extreme(x: np.ndarray, length: int, highest: bool) -> np.ndarray:
    """Max/min over the last `length` bars, over what exists at the start; NaNs skipped."""
    n = len(x)
    out = np.full(n, NAN)
    from collections import deque
    dq: deque[int] = deque()
    for i in range(n):
        v = x[i]
        if v == v:
            if highest:
                while dq and x[dq[-1]] <= v:
                    dq.pop()
            else:
                while dq and x[dq[-1]] >= v:
                    dq.pop()
            dq.append(i)
        while dq and dq[0] <= i - length:
            dq.popleft()
        if dq:
            out[i] = x[dq[0]]
    return out


def _ema(x: np.ndarray, alpha: float) -> np.ndarray:
    """Seeded with the first finite value; NaN inputs give NaN and leave the state alone."""
    n = len(x)
    out = np.full(n, NAN)
    acc = NAN
    for i in range(n):
        v = x[i]
        if v != v:
            continue
        acc = v if acc != acc else acc + alpha * (v - acc)
        out[i] = acc
    return out


def _wma(x: np.ndarray, length: int) -> np.ndarray:
    n = len(x)
    out = np.full(n, NAN)
    if length < 1 or n < length:
        return out
    w = np.arange(1, length + 1, dtype=float)
    windows = np.lib.stride_tricks.sliding_window_view(x, length)
    out[length - 1:] = windows @ w / w.sum()
    return out


class _Eval:
    """One evaluation of a parsed script over one set of bars."""

    def __init__(self, script: Script, bars: Bars, inputs: dict | None):
        self.s = script
        self.n = n = len(bars.close)
        o, h, l, c, v = (np.asarray(a, dtype=float) for a in
                         (bars.open, bars.high, bars.low, bars.close, bars.volume))
        self.price = {"open": o, "high": h, "low": l, "close": c, "volume": v,
                      "hl2": (h + l) / 2, "hlc3": (h + l + c) / 3, "ohlc4": (o + h + l + c) / 4}
        self.agg = float(bars.aggregation_ms)
        self.window_start = min(max(int(bars.window_start), 0), max(n - 1, 0))
        self.values: dict[str, object] = {}
        self.inputs = self._inputs(inputs or {})
        self.vec_cache: dict[int, object] = {}
        self.members: set[str] = set()

    # -- inputs
    def _inputs(self, overrides: dict) -> dict[str, object]:
        vals: dict[str, object] = {}
        lowered = {str(k).lower(): v for k, v in overrides.items()}
        for key, spec in self.s.inputs.items():
            raw = lowered.get(key, spec.default)
            vals[key] = _coerce_input(spec, raw)
        return vals

    # -- vector evaluation
    def vec(self, node: Node):
        if isinstance(node, Num):
            return node.value
        if isinstance(node, Str):
            return node.value
        if isinstance(node, Name):
            kind, v = _resolve_name(self.s, node)
            if kind == "def":
                return self.values[v]
            if kind == "input":
                spec = self.s.inputs[v]
                val = self.inputs[v]
                if spec.kind == "price":
                    return self.price[val]
                if spec.kind == "boolean":
                    return 1.0 if val else 0.0
                if spec.kind in ("enum", "averagetype"):
                    return str(val).lower()
                return val
            if kind == "price":
                return self.price[v]
            return v
        if isinstance(node, Index):
            base = self.vec(node.expr)
            off = self.vec(node.offset)
            if isinstance(off, np.ndarray):
                return self._gather(base, off, node)
            k = self._offset(off, node)
            return _shift(base, k, self.n)
        if isinstance(node, Unary):
            v = self.vec(node.expr)
            self._numeric(v, node)
            if node.op == "-":
                return -v
            t = _truth(v)
            return (~t).astype(float) if isinstance(t, np.ndarray) else float(not t)
        if isinstance(node, Bin):
            return self._bin(node, self.vec(node.left), self.vec(node.right))
        if isinstance(node, IfExpr):
            cond = self.vec(node.cond)
            self._numeric(cond, node)
            if not isinstance(cond, np.ndarray):
                return self.vec(node.then) if _truth(cond) else self.vec(node.other)
            a, b = self.vec(node.then), self.vec(node.other)
            if isinstance(a, str) or isinstance(b, str):
                raise ThinkScriptError("text that changes bar by bar is only supported in AddLabel",
                                       node.line, node.col)
            return np.where(_truth(cond), a, b).astype(float)
        if isinstance(node, Call):
            return self._call(node)
        raise ThinkScriptError("unsupported expression", node.line, node.col)

    def _numeric(self, v, node: Node) -> None:
        if isinstance(v, str):
            raise ThinkScriptError("text used where a number is needed", node.line, node.col)

    def _offset(self, off, node: Node) -> int:
        if isinstance(off, str) or not math.isfinite(off):
            raise ThinkScriptError("an offset must be a finite number", node.line, node.col)
        k = int(round(off))
        if k < 0:
            raise ThinkScriptError("negative offsets look into the future and are not supported",
                                   node.line, node.col)
        if k > MAX_LOOKBACK:
            raise ThinkScriptError(f"offset {k} is beyond the {MAX_LOOKBACK}-bar limit", node.line, node.col)
        return k

    def _gather(self, base, off: np.ndarray, node: Node):
        if not isinstance(base, np.ndarray):
            return base
        idx = np.arange(self.n) - np.nan_to_num(np.round(off), nan=-1.0).astype(int)
        if (off < 0).any():
            raise ThinkScriptError("negative offsets look into the future and are not supported",
                                   node.line, node.col)
        ok = (idx >= 0) & (idx < self.n) & np.isfinite(off)
        out = np.full(self.n, NAN)
        out[ok] = base[idx[ok]]
        return out

    def _bin(self, node: Bin, a, b):
        op = node.op
        if op == "+" and (isinstance(a, str) or isinstance(b, str)):
            if isinstance(a, np.ndarray) or isinstance(b, np.ndarray):
                raise ThinkScriptError("text joined to a value that changes bar by bar is only "
                                       "supported in AddLabel", node.line, node.col)
            return (a if isinstance(a, str) else _fmt_number(a)) + (b if isinstance(b, str) else _fmt_number(b))
        if op in ("==", "!=") and (isinstance(a, str) or isinstance(b, str)):
            if not (isinstance(a, str) and isinstance(b, str)):
                raise ThinkScriptError("comparing text with a number", node.line, node.col)
            return float((a.lower() == b.lower()) == (op == "=="))
        self._numeric(a, node)
        self._numeric(b, node)
        with np.errstate(all="ignore"):
            if op == "+":
                return a + b
            if op == "-":
                return a - b
            if op == "*":
                return a * b
            if op == "/":
                if isinstance(a, np.ndarray) or isinstance(b, np.ndarray):
                    return np.divide(a, b)
                return _div(a, b)
            if op == "%":
                return np.fmod(a, b) if isinstance(a, np.ndarray) or isinstance(b, np.ndarray) else (math.fmod(a, b) if b else NAN)
            if op in ("==", "!=", "<", ">", "<=", ">="):
                fn = {"==": np.equal, "!=": np.not_equal, "<": np.less, ">": np.greater,
                      "<=": np.less_equal, ">=": np.greater_equal}[op]
                r = fn(a, b)
                return r.astype(float) if isinstance(r, np.ndarray) else float(r)
            if op in ("and", "or"):
                ta, tb = _truth(a), _truth(b)
                r = (ta & tb) if op == "and" else (ta | tb)
                return r.astype(float) if isinstance(r, np.ndarray) else float(r)
            if op.startswith("crosses_"):
                return self._cross(_full(a, self.n), _full(b, self.n), op[8:])
        raise ThinkScriptError(f"unsupported operator {op}", node.line, node.col)

    def _cross(self, a: np.ndarray, b: np.ndarray, direction: str) -> np.ndarray:
        pa, pb = _shift(a, 1, self.n), _shift(b, 1, self.n)
        with np.errstate(invalid="ignore"):
            up = (a > b) & (pa <= pb)
            dn = (a < b) & (pa >= pb)
        r = up if direction == "above" else dn if direction == "below" else (up | dn)
        return r.astype(float)

    def _length(self, node: Call, idx: int, default: int) -> int:
        if len(node.args) <= idx:
            return default
        v = self.vec(node.args[idx])
        if isinstance(v, np.ndarray) or isinstance(v, str) or not math.isfinite(v):
            raise ThinkScriptError(f"{node.name}(): the length must be a fixed, finite number",
                                   node.line, node.col)
        k = int(round(v))
        if not 1 <= k <= MAX_LOOKBACK:
            raise ThinkScriptError(f"{node.name}(): length {k} is outside 1..{MAX_LOOKBACK}", node.line, node.col)
        return k

    def _series_arg(self, node: Call, idx: int = 0) -> np.ndarray:
        if len(node.args) <= idx:
            return self.price["close"]
        v = self.vec(node.args[idx])
        self._numeric(v, node)
        return _full(v, self.n).astype(float)

    def _call(self, node: Call):
        name = node.name
        if name in _SERIES_FUNCS or name in ("barnumber",):
            if id(node) in self.vec_cache:
                return self.vec_cache[id(node)]
        r = self._call_uncached(node)
        if name in _SERIES_FUNCS:
            self.vec_cache[id(node)] = r
        return r

    def _call_uncached(self, node: Call):
        name, args, n = node.name, node.args, self.n
        with np.errstate(all="ignore"):
            if name == "compoundvalue":
                k = self._offset(self.vec(args[0]), node)
                a, b = self.vec(args[1]), self.vec(args[2])
                self._numeric(a, node)
                self._numeric(b, node)
                out = _full(a, n).copy()
                out[:k] = _full(b, n)[:k]
                return out
            if name == "if":
                return self.vec(IfExpr(args[0], args[1], args[2], node.line, node.col))
            if name in _ELEMENTWISE:
                vals = [self.vec(a) for a in args]
                for v in vals:
                    self._numeric(v, node)
                return _ELEMENTWISE[name](*vals)
            if name == "average":
                return _rolling_mean(self._series_arg(node), self._length(node, 1, 12))
            if name == "sum":
                return _rolling_sum(self._series_arg(node), self._length(node, 1, 12))
            if name == "stdev":
                return _rolling_std(self._series_arg(node), self._length(node, 1, 12))
            if name == "wma":
                return _wma(self._series_arg(node), self._length(node, 1, 9))
            if name == "expaverage":
                return _ema(self._series_arg(node), 2.0 / (self._length(node, 1, 12) + 1))
            if name == "wildersaverage":
                return _ema(self._series_arg(node), 1.0 / self._length(node, 1, 12))
            if name == "movingaverage":
                kind = self.vec(args[0])
                if not isinstance(kind, str) or kind not in AVERAGE_TYPES:
                    raise ThinkScriptError("MovingAverage needs an AverageType first", node.line, node.col)
                x = self._series_arg(node, 1)
                length = self._length(node, 2, 12)
                return _moving_average(kind, x, length)
            if name in ("highest", "lowest"):
                return _rolling_extreme(self._series_arg(node), self._length(node, 1, 12), name == "highest")
            if name == "truerange":
                h, c, l = (self._series_arg(node, i) for i in range(3))
                pc = _shift(c, 1, n)
                return np.fmax(h, pc) - np.fmin(l, pc)
            if name == "getvalue":
                base = self.vec(args[0])
                off = self.vec(args[1])
                if isinstance(off, np.ndarray):
                    return self._gather(base, off, node)
                return _shift(base, self._offset(off, node), n)
            if name == "totalsum":
                return np.cumsum(np.nan_to_num(self._series_arg(node)))
            if name == "crosses":
                direction = "any"
                if len(args) == 3:
                    d = self.vec(args[2])
                    if not (isinstance(d, str) and d.startswith("cross:")):
                        raise ThinkScriptError("Crosses needs a CrossingDirection third", node.line, node.col)
                    direction = d[6:]
                return self._cross(self._series_arg(node, 0), self._series_arg(node, 1), direction)
            if name in ("highestall", "lowestall"):
                x = self._series_arg(node)[self.window_start:]
                x = x[np.isfinite(x)]
                if not len(x):
                    return NAN
                return float(x.max() if name == "highestall" else x.min())
            if name == "barnumber":
                return np.arange(1, n + 1, dtype=float)
            if name == "getaggregationperiod":
                return self.agg
            if name in ("createcolor", "getcolor"):
                return _const(self.s, node)
            if name in ("concat", "astext", "asdollars", "aspercent", "asprice"):
                vals = [self.vec(a) for a in args]
                if any(isinstance(v, np.ndarray) for v in vals):
                    raise ThinkScriptError(f"{name}() of a value that changes bar by bar is only "
                                           "supported in AddLabel", node.line, node.col)
                return _text_fn(name, vals)
        raise ThinkScriptError(f"unsupported function {name}()", node.line, node.col)

    # -- bar-by-bar evaluation for a recursive group
    def scalar(self, node: Node):
        """Compile ``node`` into f(i) -> float | str, for the recursive loop."""
        if isinstance(node, Num) or isinstance(node, Str):
            v = node.value
            return lambda i: v
        if isinstance(node, Name):
            kind, v = _resolve_name(self.s, node)
            if kind == "def" and v in self.members:
                arr = self.values[v]
                return lambda i: arr[i]
            val = self.vec(node)
            if isinstance(val, np.ndarray):
                return lambda i: val[i]
            return lambda i: val
        if isinstance(node, Index):
            off = self.vec(node.offset)
            if isinstance(off, np.ndarray):
                raise ThinkScriptError("an offset that changes bar by bar cannot be used in a "
                                       "recursive definition", node.line, node.col)
            k = self._offset(off, node)
            inner = self.scalar(node.expr)
            return lambda i: inner(i - k) if i - k >= 0 else NAN
        if isinstance(node, Unary):
            inner = self.scalar(node.expr)
            if node.op == "-":
                return lambda i: -inner(i)
            return lambda i: float(not _truth(inner(i)))
        if isinstance(node, Bin):
            fa, fb = self.scalar(node.left), self.scalar(node.right)
            op = node.op
            if op == "and":
                return lambda i: float(_truth(fa(i)) and _truth(fb(i)))
            if op == "or":
                return lambda i: float(_truth(fa(i)) or _truth(fb(i)))
            if op.startswith("crosses_"):
                val = self.vec(node)
                return lambda i: val[i]
            return lambda i: self._scalar_bin(node, fa(i), fb(i))
        if isinstance(node, IfExpr) or (isinstance(node, Call) and node.name == "if"):
            c, a, b = (node.cond, node.then, node.other) if isinstance(node, IfExpr) else node.args
            fc, fa, fb = self.scalar(c), self.scalar(a), self.scalar(b)
            return lambda i: fa(i) if _truth(fc(i)) else fb(i)
        if isinstance(node, Call):
            name = node.name
            if name == "compoundvalue":
                k = self._offset(self.vec(node.args[0]), node)
                fa, fb = self.scalar(node.args[1]), self.scalar(node.args[2])
                return lambda i: fa(i) if i >= k else fb(i)
            if name in _ELEMENTWISE:
                fs = [self.scalar(a) for a in node.args]
                fn = _ELEMENTWISE[name]
                if len(fs) == 1:
                    f0 = fs[0]
                    return lambda i: float(fn(f0(i)))
                if len(fs) == 2:
                    f0, f1 = fs
                    return lambda i: float(fn(f0(i), f1(i)))
                return lambda i: float(fn(*[f(i) for f in fs]))
            if name == "barnumber":
                return lambda i: float(i + 1)
            # A series function whose arguments do not involve the group:
            # computed once as an array (_order refused the other case).
            val = self.vec(node)
            if isinstance(val, np.ndarray):
                return lambda i: val[i]
            return lambda i: val
        raise ThinkScriptError("unsupported expression", node.line, node.col)

    def _scalar_bin(self, node: Bin, a, b):
        if isinstance(a, str) or isinstance(b, str):
            return self._bin(node, a, b)
        op = node.op
        if op == "+":
            return a + b
        if op == "-":
            return a - b
        if op == "*":
            return a * b
        if op == "/":
            return _div(a, b)
        if op == "%":
            return math.fmod(a, b) if b else NAN
        if op == "==":
            return float(a == b)
        if op == "!=":
            return float(a != b)
        if op == "<":
            return float(a < b)
        if op == ">":
            return float(a > b)
        if op == "<=":
            return float(a <= b)
        if op == ">=":
            return float(a >= b)
        raise ThinkScriptError(f"unsupported operator {op}", node.line, node.col)

    # -- the whole script
    def run(self) -> Result:
        s = self.s
        notes = list(s.notes)
        with np.errstate(all="ignore"):
            for group in _order(s):
                if len(group) == 1 and not any(w == group[0] for w, _, _ in _refs(s, s.defs[group[0]][1])):
                    k = group[0]
                    self.values[k] = self.vec(s.defs[k][1])
                    continue
                self.members = set(group)
                for k in group:
                    self.values[k] = np.full(self.n, NAN)
                fns = [(self.values[k], self.scalar(s.defs[k][1]), k) for k in group]
                for i in range(self.n):
                    for arr, fn, k in fns:
                        v = fn(i)
                        if isinstance(v, str):
                            expr = s.defs[k][1]
                            raise ThinkScriptError("a recursive definition must be a number",
                                                   expr.line, expr.col)
                        arr[i] = v
                self.members = set()

            hide = (("hide_on_intraday" in s.declares and self.agg < AGGREGATION["day"]) or
                    ("hide_on_daily" in s.declares and self.agg >= AGGREGATION["day"]))
            if hide:
                notes.append("The script declares it is hidden on this bar size.")
            plots = []
            for k in s.plot_order:
                v = self.values[k]
                if isinstance(v, str):
                    expr = s.defs[k][1]
                    raise ThinkScriptError("a plot must be a number", expr.line, expr.col)
                st = s.styles[k]
                plots.append({
                    "name": s.defs[k][0],
                    "values": _full(v, self.n).astype(float),
                    "color": st.color,
                    "weight": st.weight,
                    "style": st.style,
                    "hidden": st.hidden or hide,
                })
            labels = []
            last = self.n - 1
            for args, line, col in s.labels:
                try:
                    vis = self._at(args[0], last)
                    if not _truth(vis):
                        continue
                    text = self._at(args[1], last) if len(args) > 1 else ""
                    color = self._at(args[2], last) if len(args) > 2 else None
                except ThinkScriptError:
                    raise
                if not isinstance(text, str):
                    text = _fmt_number(float(text))
                labels.append({"text": text,
                               "color": color if isinstance(color, str) and color.startswith("#") else None})
        return Result(s.lower, plots, labels, [x.to_dict() for x in s.inputs.values()], notes)

    def _at(self, node: Node, i: int):
        """A label argument at bar i, text allowed."""
        if isinstance(node, Bin) and node.op == "+":
            a, b = self._at(node.left, i), self._at(node.right, i)
            if isinstance(a, str) or isinstance(b, str):
                return (a if isinstance(a, str) else _fmt_number(float(a))) + \
                       (b if isinstance(b, str) else _fmt_number(float(b)))
            return a + b
        if isinstance(node, IfExpr) or (isinstance(node, Call) and node.name == "if"):
            c, a, b = (node.cond, node.then, node.other) if isinstance(node, IfExpr) else node.args
            return self._at(a, i) if _truth(self._at(c, i)) else self._at(b, i)
        if isinstance(node, Call) and node.name in ("concat", "astext", "asdollars", "aspercent", "asprice"):
            return _text_fn(node.name, [self._at(a, i) for a in node.args])
        v = self.vec(node)
        if isinstance(v, np.ndarray):
            return float(v[i])
        return v


_ELEMENTWISE = {
    "absvalue": np.abs, "sqrt": np.sqrt, "exp": np.exp, "log": np.log, "lg": np.log10,
    "power": np.power, "floor": np.floor, "ceil": np.ceil, "sign": np.sign,
    "max": np.maximum, "min": np.minimum, "sin": np.sin, "cos": np.cos, "tan": np.tan,
    "asin": np.arcsin, "acos": np.arccos, "atan": np.arctan,
    "isnan": lambda x: (np.isnan(x).astype(float) if isinstance(x, np.ndarray) else float(x != x)),
    "round": lambda x, d=2: _round(x, d, np.round),
    "rounddown": lambda x, d=2: _round(x, d, np.trunc),
    "roundup": lambda x, d=2: _round(x, d, lambda v: np.sign(v) * np.ceil(np.abs(v))),
    "between": lambda x, a, b: ((np.asarray(x) >= a) & (np.asarray(x) <= b)).astype(float)
    if isinstance(x, np.ndarray) else float(a <= x <= b),
}


def _div(a: float, b: float) -> float:
    if b == 0:
        return NAN if a == 0 or a != a else math.copysign(math.inf, a)
    return a / b


def _round(x, digits, fn):
    if isinstance(digits, np.ndarray):
        raise ThinkScriptError("Round(): the number of digits must be fixed")
    m = 10.0 ** int(digits)
    return fn(np.asarray(x) * m) / m if isinstance(x, np.ndarray) else float(fn(x * m) / m)


def _moving_average(kind: str, x: np.ndarray, length: int) -> np.ndarray:
    if kind == "simple":
        return _rolling_mean(x, length)
    if kind == "exponential":
        return _ema(x, 2.0 / (length + 1))
    if kind == "wilders":
        return _ema(x, 1.0 / length)
    if kind == "weighted":
        return _wma(x, length)
    half = max(int(length / 2), 1)
    root = max(int(round(math.sqrt(length))), 1)
    return _wma(2 * _wma(x, half) - _wma(x, length), root)


def _text_fn(name: str, vals: list):
    if name == "concat":
        return "".join(v if isinstance(v, str) else _fmt_number(float(v)) for v in vals)
    v = vals[0]
    if isinstance(v, str):
        return v
    v = float(v)
    if name == "asdollars":
        return "N/A" if v != v else f"${v:,.2f}"
    if name == "aspercent":
        return "N/A" if v != v else f"{v * 100:.2f}%"
    if name == "asprice":
        return "N/A" if v != v else f"{v:.2f}"
    return _fmt_number(v)


def _coerce_input(spec: InputSpec, raw) -> object:
    """An input value from the UI, checked against the input's type."""
    if spec.kind == "number":
        try:
            v = float(raw)
        except (TypeError, ValueError):
            raise ThinkScriptError(f"input {spec.name}: {raw!r} is not a number") from None
        if not math.isfinite(v):
            raise ThinkScriptError(f"input {spec.name}: {raw!r} is not a finite number")
        return v
    if spec.kind == "boolean":
        if isinstance(raw, str):
            if raw.lower() in ("yes", "true", "1", "on"):
                return True
            if raw.lower() in ("no", "false", "0", "off"):
                return False
            raise ThinkScriptError(f"input {spec.name}: {raw!r} is not yes or no")
        return bool(raw)
    if spec.kind in ("enum", "averagetype", "price"):
        for o in spec.options:
            if str(raw).lower() == o.lower():
                return o.lower() if spec.kind != "enum" else o
        raise ThinkScriptError(f"input {spec.name}: {raw!r} is not one of {', '.join(spec.options)}")
    return str(raw)


def evaluate(script: Script | str, bars: Bars, inputs: dict | None = None) -> Result:
    """Run a script over bars. Raises ThinkScriptError for a script or input
    that cannot run; the caller reports it and keeps drawing the chart."""
    if isinstance(script, str):
        script = parse(script)
    if len(bars.close) == 0:
        raise ThinkScriptError("no bars to run the study on")
    try:
        return _Eval(script, bars, inputs).run()
    except ThinkScriptError:
        raise
    except RecursionError:
        raise ThinkScriptError("the script is nested too deeply") from None
    except Exception as exc:        # a gap in the checks above: report it, never crash the chart
        raise ThinkScriptError(f"the study could not run ({type(exc).__name__}: {exc})") from None
