"""P-Bars scan: the open p-bars of a fixed list of large stocks, for the P-Bars view.

The list is QQQ and SPY, the 25 largest Nasdaq-100 holdings and the 30 Dow
stocks, one fetch each of the 5-minute extended-hours bars the Chart view's P-Bars pane
uses, so a p-bar here is the same p-bar there. Only open ones are listed: a
closed or expired target is not a level any more.

The chances are ``pbars.py``'s: distance, volatility and time left. A high
one means the target is near for how much that stock moves, not that the
wick pulls price toward it.

The stock lists are fixed here with the date they were read, not fetched: index
membership changes a few times a year, and weights move daily, so a ticker
that has left the Nasdaq-100 top 25 stays scanned until this list is edited.
"""

from __future__ import annotations

__all__ = ["GROUPS", "LISTS_AS_OF", "RULE", "groups_of", "names", "rows", "stale_rows", "symbols"]

#: The day the two stock lists below were read.
LISTS_AS_OF = "2026-12-18"

#: The two index ETFs, the Nasdaq-100's and the S&P 500's.
INDEX_ETFS: tuple[tuple[str, str], ...] = (
    ("QQQ", "Invesco QQQ Trust"), ("SPY", "SPDR S&P 500 ETF Trust"),
)

#: Invesco QQQ's 25 largest holdings by weight, largest first. Both Alphabet
#: share classes are holdings, so both are here.
NDX_TOP25: tuple[tuple[str, str], ...] = (
    ("AAPL", "Apple"), ("NVDA", "NVIDIA"), ("MSFT", "Microsoft"), ("AMZN", "Amazon"),
    ("MU", "Micron Technology"), ("AMD", "Advanced Micro Devices"), ("META", "Meta Platforms"),
    ("TSLA", "Tesla"), ("AVGO", "Broadcom"), ("SPCX", "Space Exploration Technologies"),
    ("GOOGL", "Alphabet (class A)"), ("WMT", "Walmart"), ("GOOG", "Alphabet (class C)"),
    ("CSCO", "Cisco Systems"), ("PLTR", "Palantir Technologies"), ("COST", "Costco Wholesale"),
    ("PANW", "Palo Alto Networks"), ("INTC", "Intel"), ("TXN", "Texas Instruments"),
    ("CRWD", "CrowdStrike"), ("AMAT", "Applied Materials"), ("AMGN", "Amgen"),
    ("NFLX", "Netflix"), ("LRCX", "Lam Research"), ("LIN", "Linde"),
)

#: The 30 Dow Jones Industrial Average stocks, by ticker.
DOW30: tuple[tuple[str, str], ...] = tuple(sorted((
    ("AAPL", "Apple"), ("AMGN", "Amgen"), ("AMZN", "Amazon"), ("AXP", "American Express"),
    ("BA", "Boeing"), ("CAT", "Caterpillar"), ("CRM", "Salesforce"), ("CSCO", "Cisco Systems"),
    ("CVX", "Chevron"), ("DIS", "Walt Disney"), ("GOOGL", "Alphabet (class A)"),
    ("GS", "Goldman Sachs"), ("HD", "Home Depot"), ("HON", "Honeywell"), ("IBM", "IBM"),
    ("JNJ", "Johnson & Johnson"), ("JPM", "JPMorgan Chase"), ("KO", "Coca-Cola"),
    ("MCD", "McDonald's"), ("MMM", "3M"), ("MRK", "Merck"), ("MSFT", "Microsoft"),
    ("NKE", "Nike"), ("NVDA", "NVIDIA"), ("PG", "Procter & Gamble"), ("SHW", "Sherwin-Williams"),
    ("TRV", "Travelers"), ("UNH", "UnitedHealth"), ("V", "Visa"), ("WMT", "Walmart"),
)))

GROUPS: dict[str, dict] = {
    "etf": {"label": "QQQ & SPY", "members": INDEX_ETFS,
            "source": "the Nasdaq-100 and S&P 500 index ETFs"},
    "ndx": {"label": "Nasdaq-100 top 25", "members": NDX_TOP25,
            "source": "Invesco QQQ holdings by weight, from stockanalysis.com"},
    "dow": {"label": "Dow 30", "members": DOW30,
            "source": "SPDR DIA holdings, from stockanalysis.com, and Wikipedia"},
}

RULE: dict[str, str] = {
    "key": "pbar_scan", "name": "P-Bars scan",
    "text": "Every open p-bar of QQQ, SPY, the 25 largest Nasdaq-100 holdings and the 30 Dow stocks "
            f"(stock lists as of {LISTS_AS_OF}), found on each one's 5-minute extended-hours bars as on the Chart "
            "view. Only open p-bars are listed: one leaves the table once normal trading reaches its "
            "target (closed) or 10 trading days pass (expired), and the Chart view's P-Bars pane shows "
            "it from then on. A row is highlighted when its chance is at least the threshold chosen. The chance "
            "is distance, volatility and time only: a high one means the target is near for that "
            "stock, not that the wick pulls price there.",
}


def symbols() -> list[str]:
    """Every ticker scanned, each once: QQQ and SPY, the Nasdaq-100 list,
    then the Dow's others."""
    out: list[str] = []
    for g in GROUPS.values():
        out += [s for s, _ in g["members"] if s not in out]
    return out


def names() -> dict[str, str]:
    """Ticker -> company name."""
    return {s: n for g in GROUPS.values() for s, n in g["members"]}


def groups_of(symbol: str) -> list[str]:
    """The keys of the groups ``symbol`` belongs to, in ``GROUPS`` order."""
    return [k for k, g in GROUPS.items() if any(s == symbol for s, _ in g["members"])]


def rows(symbol: str, block: dict) -> list[dict]:
    """The open p-bars in a ``pbars.find`` block, one row each.

    ``left`` is the move from the last price to the target and ``left_pct``
    the same in % of that price; ``went_opposite`` is true when price has
    already run the same distance the other way (to ``opp``), at ``opp_time``,
    ``opp_days`` trading days after the p-bar; ``opp_move_4h`` is how far it
    went that way in the first four hours. The rest is the p-bar as
    ``pbars.find`` gave it.
    """
    price = block.get("price")
    if not price:
        return []
    out = []
    for p in block["items"]:
        if p["status"] != "open":
            continue
        left = p["tip"] - price
        out.append({
            "symbol": symbol, "side": p["side"], "tip": p["tip"], "ref": p["ref"], "price": price,
            "left": left, "left_pct": 100.0 * left / price, "move": p["move"], "time": p["time"],
            "days": p["days"], "forming": p["forming"], "chance": p["chance"],
            "chance_4h": p["chance_4h"], "chance_4h_start": p["chance_4h_start"],
            "opp": p["opp"], "opp_chance_4h": p["opp_chance_4h"],
            "went_opposite": p["opp_time"] is not None, "opp_time": p["opp_time"], "opp_days": p["opp_days"],
            "opp_move_4h": p["opp_move_4h"], "opp_move_4h_price": p["opp_move_4h_price"],
            "opp_move_4h_partial": p["opp_move_4h_partial"],
        })
    return out


def stale_rows(symbol: str, stored: list[dict]) -> list[dict]:
    """Stored open p-bars (``store.pbar_history``) as rows, for a stock whose
    bars did not load this time. ``price``, ``left`` and the chances are as
    they were at ``as_of``, when the p-bar was last seen; ``stale`` says so.
    """
    out = []
    for p in stored:
        price = p.get("price")
        if not price:
            continue
        left = p["tip"] - price
        out.append({
            "symbol": symbol, "side": p["side"], "tip": p["tip"], "ref": p["ref"], "price": price,
            "left": left, "left_pct": 100.0 * left / price, "move": p["move"], "time": p["time"],
            "days": p["days"], "forming": False, "chance": p["chance"],
            "chance_4h": p["chance_4h"], "chance_4h_start": p["chance_4h_start"],
            "opp": p["opp"], "opp_chance_4h": p["opp_chance_4h"],
            "went_opposite": p["opp_time"] is not None, "opp_time": p["opp_time"],
            "opp_days": None, "opp_move_4h": None,  # not stored
            "opp_move_4h_price": None, "opp_move_4h_partial": None,
            "stale": True, "as_of": p["last_seen"],
        })
    return out
