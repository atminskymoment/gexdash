"""The Gamma History view: net dealer gamma per day for SPX and QQQ.

Two sources, never joined into one line
---------------------------------------
Dealer gamma is a model, not a measurement. Two models of the same day differ
in level and at times in sign, so each source is its own series and the
payload names the one it carries.

**gexdash**: this app's own model over the chain snapshots it has stored
(``store.py``). Schwab serves no past open interest, so this series cannot be
backfilled: it has one point for each session a chain was fetched in, and grows
from there. Per snapshot it is :func:`exposure.net_gamma` with the default
config (dealers long calls, short puts; $ of delta per 1% move) over every
stored expiry up to 60 days out. Contracts expiring on the session date itself
are left out: a snapshot taken after the close no longer has them, one taken
in the morning does, and the series would jump with the time of the fetch.

**imported**: a CSV the reader supplies, kept in Postgres when
``GEXDASH_DATABASE_URL`` is set (``db.py``), else at
``$GEXDASH_HOME/gamma/<SYMBOL>.csv``. Any file with a date column and a gamma
column works. SqueezeMetrics publishes one for the S&P 500 (``DIX.csv``, the CSV
button at https://squeezemetrics.com/monitor/dix), daily from May 2011. gexdash
does not download it: their terms rule out systematic retrieval, so fetching a
new copy is the reader's own click. Nothing comparable was found for QQQ.

Nothing here runs at import time.
"""

from __future__ import annotations

import csv
import io
import math
import os
from datetime import date, datetime, timezone
from pathlib import Path

from . import db, exposure
from .exposure import ExposureConfig
from .sessions import EXCHANGE_TZ, previous_session
from .store import ChainStore, _has_open_interest

__all__ = ["SYMBOLS", "GammaImportError", "parse_csv", "save_import", "load_import",
           "session_of", "recorded", "history"]

#: The charts on the view, in order.
SYMBOLS = ("SPX", "QQQ")

WINDOW = "60dte"
_CONFIG = ExposureConfig(expiry_window=WINDOW)

#: Stored with each computed day. Change it whenever the calculation changes,
#: and every stored day is recomputed from its snapshot.
METHOD = f"1:{WINDOW}:{_CONFIG.dealer_sign}:r{_CONFIG.risk_free_rate}:ex-same-day"

MAX_CSV_CHARS = 5_000_000
_DATE_COLUMNS = ("date", "day", "time")
_GAMMA_COLUMNS = ("gex", "net_gex", "net gex", "netgex", "total_gex", "gamma", "net_gamma", "net gamma")
_PRICE_COLUMNS = ("price", "close", "spot")


class GammaImportError(ValueError):
    """A CSV that cannot be used, with the reason to show."""


# ------------------------------------------------------------------ import


def import_path(symbol: str) -> Path:
    """Resolved per call, so GEXDASH_HOME is honoured after import."""
    if symbol not in SYMBOLS:
        raise GammaImportError(f"symbol must be one of {list(SYMBOLS)}")
    return Path(os.environ.get("GEXDASH_HOME", Path.home() / ".gexdash")) / "gamma" / f"{symbol}.csv"


def _parse_date(text: str) -> date:
    text = text.strip()
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return datetime.strptime(text.split()[0], "%m/%d/%Y").date()


def _parse_number(text: str) -> float:
    v = float(text.replace(",", "").replace("$", "").strip())
    if not math.isfinite(v):
        raise ValueError(text)
    return v


def parse_csv(text: str) -> dict:
    """``{"label", "date", "gex", "price"}`` from a CSV, oldest day first.

    Needs a date column (ISO or M/D/YYYY) and a gamma column, in dollars. A row
    with no gamma value is skipped; one that cannot be read refuses the file,
    with its line number, rather than leaving a hole nobody sees. A date given
    twice keeps its last row.
    """
    if len(text) > MAX_CSV_CHARS:
        raise GammaImportError("the file is over 5 MB")
    if text.lstrip("\ufeff \r\n\t")[:1] == "<":
        raise GammaImportError("that is a web page, not a CSV file")
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    names = {str(n).strip().lower(): n for n in reader.fieldnames or [] if n}

    def column(options):
        return next((names[o] for o in options if o in names), None)

    d_col, g_col, p_col = column(_DATE_COLUMNS), column(_GAMMA_COLUMNS), column(_PRICE_COLUMNS)
    if d_col is None or g_col is None:
        raise GammaImportError(
            f"the file needs a 'date' column and a 'gex' column; it has {', '.join(names) or 'no header'}")

    rows: dict[date, tuple[float, float | None]] = {}
    for row in reader:
        raw = (row.get(g_col) or "").strip()
        if not raw:
            continue
        try:
            day, gex = _parse_date(row.get(d_col) or ""), _parse_number(raw)
        except (ValueError, IndexError):
            raise GammaImportError(
                f"line {reader.line_num}: cannot read {row.get(d_col)!r}, {raw!r}") from None
        try:
            price = _parse_number(row.get(p_col) or "") if p_col else None
        except ValueError:
            price = None
        rows[day] = (gex, price)
    if len(rows) < 2:
        raise GammaImportError("the file has fewer than two days of data")

    days = sorted(rows)
    return {
        # SqueezeMetrics' file is the one that carries their dark-pool index beside GEX.
        "label": "SqueezeMetrics" if "dix" in names else "Imported CSV",
        "date": [d.isoformat() for d in days],
        "gex": [rows[d][0] for d in days],
        "price": [rows[d][1] for d in days],
    }


def save_import(symbol: str, text: str) -> dict:
    """Check a CSV, then make it ``symbol``'s imported history. Replaces the
    previous one whole: merging files from two vendors would splice two models."""
    path = import_path(symbol)
    parsed = parse_csv(text)
    pg = db.pg_store()
    if pg is not None:
        pg.save_gamma_import(symbol, parsed)
        return parsed
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".csv.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return parsed


def load_import(symbol: str) -> dict | None:
    """The imported series, or None when there is none."""
    path = import_path(symbol)
    pg = db.pg_store()
    if pg is not None:
        return pg.load_gamma_import(symbol)
    if not path.exists():
        return None
    return parse_csv(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- recorded


def session_of(fetched_at: datetime) -> date:
    """The session a snapshot describes: the day itself from the 09:30 ET open,
    the previous weekday before it and at weekends. Holidays are not modelled."""
    if fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=timezone.utc)
    et = fetched_at.astimezone(EXCHANGE_TZ)
    day = et.date()
    if day.weekday() >= 5 or (et.hour, et.minute) < (9, 30):
        return previous_session(day)
    return day


def recorded(store: ChainStore, symbol: str) -> list[dict]:
    """gexdash's own series: one row per session, oldest first.

    Each snapshot is computed once and the result stored beside it, keyed by its
    fetch time, so a year of chains is not re-priced on every page load.
    Synthetic (mock) snapshots and ones without open interest are left out. Two
    snapshots of one session keep the later.
    """
    done = store.gamma_rows(symbol)
    by_session: dict[date, dict] = {}
    for day, fetched_at, provider in store.snapshot_index(symbol):
        if provider == "mock":
            continue
        row = done.get(day)
        if row is None or row["fetched_at"] != fetched_at or row["method"] != METHOD:
            chain = store.load(symbol, day)
            if chain is None:
                continue
            session = session_of(chain.asof)
            net = exposure.net_gamma(chain, _CONFIG, after=session) if _has_open_interest(chain) else None
            row = {"fetched_at": fetched_at, "method": METHOD, "session": session.isoformat(),
                   "spot": chain.spot, "gex": net}
            store.save_gamma(symbol, day, row)
        if row["gex"] is None:
            continue
        session = date.fromisoformat(row["session"])
        if session not in by_session or by_session[session]["fetched_at"] < fetched_at:
            by_session[session] = row
    return [by_session[s] for s in sorted(by_session)]


# ----------------------------------------------------------------- payload


def history(store: ChainStore, symbol: str, source: str = "auto") -> dict:
    """The ``/api/gamma/history`` payload for one symbol and source.

    ``auto`` is the imported series when there is one, else gexdash's own.
    """
    notes: list[str] = []
    try:
        imported = load_import(symbol)
    except (GammaImportError, OSError, UnicodeDecodeError) as exc:
        imported = None
        notes.append(f"The imported CSV could not be read: {exc}.")
    own = recorded(store, symbol)

    sources = []
    if imported:
        sources.append({"key": "imported", "label": imported["label"], "count": len(imported["date"]),
                        "first": imported["date"][0], "last": imported["date"][-1]})
    sources.append({"key": "gexdash", "label": "gexdash", "count": len(own),
                    "first": own[0]["session"] if own else None, "last": own[-1]["session"] if own else None})
    if source == "auto" or (source == "imported" and not imported):
        source = "imported" if imported else "gexdash"

    out = {"symbol": symbol, "source": source, "sources": sources, "notes": notes}
    if source == "imported":
        out.update(source_label=imported["label"], date=imported["date"], gex=imported["gex"],
                   price=imported["price"], fetched_at=None)
        if imported["label"] == "SqueezeMetrics":
            notes.append("SqueezeMetrics' dealer-gamma model for the S&P 500, as published. It is not Nomura's: "
                         "the two often differ in level and sometimes in sign.")
    else:
        out.update(source_label="gexdash", date=[r["session"] for r in own], gex=[r["gex"] for r in own],
                   price=[r["spot"] for r in own], fetched_at=[r["fetched_at"] for r in own])
        notes.append("gexdash's own model: dealers long calls and short puts, expiries up to 60 days out, "
                     "leaving out contracts that expire that day. $ of delta per 1% move. "
                     "Not comparable in size with other vendors' figures.")
        notes.append("One point per session a chain was fetched in. Schwab serves no past open interest, "
                     "so missed days stay missing.")
    out["available"] = bool(out["date"])
    if not out["available"]:
        out["reason"] = f"no {symbol} chain with open interest has been stored yet, and no CSV is imported"
    return out
