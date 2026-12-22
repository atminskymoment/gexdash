"""Where gexdash keeps what it stores: Postgres, or SQLite and files.

``GEXDASH_DATABASE_URL`` set (``postgresql://user:password@host:5432/db``):
everything is kept in Postgres (``pgstore.py``): option-chain snapshots with
each day's open interest, net gamma per day, breadth samples, p-bars, user
studies and imported gamma history. The Docker setup (``compose.yaml``) sets
it. Unset: SQLite and files under ``GEXDASH_HOME``, as before
(``store.py``, ``studies.json``, ``gamma/*.csv``).

The Schwab login stays a file under ``GEXDASH_HOME`` either way: it is a
credential, and a database dump is shared more readily than a token file.

The first time the server starts against a database, whatever a local
install stored under ``GEXDASH_HOME`` is copied in once (:func:`import_local`)
and the copy is recorded, so nothing collected before is lost by moving.
Command line::

    python -m gexdash.db status                       # which store, and what it holds
    python -m gexdash.db import-local [--home PATH]   # copy a local install in again
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
import threading
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from .store import ChainStore

__all__ = ["URL_ENV", "database_url", "redact", "pg_store", "open_store", "import_local", "ensure_ready"]

log = logging.getLogger("uvicorn.error")

URL_ENV = "GEXDASH_DATABASE_URL"
#: ``app_meta`` key recording what :func:`import_local` copied in.
IMPORT_KEY = "local_import"

_pg = None
_pg_lock = threading.Lock()


def database_url() -> str | None:
    """The Postgres URL, or None to use SQLite. Read per call."""
    return os.environ.get(URL_ENV, "").strip() or None


def redact(url: str | None) -> str | None:
    """``url`` with its password replaced, for logs and the /connect page."""
    if not url:
        return url
    parts = urlsplit(url)
    if parts.password is None:
        return url
    host = parts.hostname or ""
    netloc = f"{parts.username or ''}:***@{host}" + (f":{parts.port}" if parts.port else "")
    return urlunsplit(parts._replace(netloc=netloc))


def pg_store():
    """The process's Postgres store, created (and migrated) on first use, or
    None when ``GEXDASH_DATABASE_URL`` is unset."""
    global _pg
    url = database_url()
    if url is None:
        return None
    with _pg_lock:
        if _pg is None or _pg.url != url:
            from .pgstore import PgStore

            if _pg is not None:
                _pg.close()
            _pg = PgStore(url)
        return _pg


def open_store(path: Path | str | None = None):
    """The store the server uses: Postgres when configured, else SQLite at
    ``path`` (default ``$GEXDASH_HOME/chains.db``)."""
    return pg_store() or ChainStore(path)


def reset() -> None:
    """Close and forget the Postgres store (tests, or a changed URL)."""
    global _pg
    with _pg_lock:
        if _pg is not None:
            _pg.close()
        _pg = None


def _home(home: Path | str | None) -> Path:
    return Path(home) if home else Path(os.environ.get("GEXDASH_HOME", Path.home() / ".gexdash"))


# ------------------------------------------------------------ local import


def import_local(pg, home: Path | str | None = None) -> dict:
    """Copy what a local install stored under ``home`` into ``pg``.

    Never overwrites: a chain snapshot, net-gamma day, breadth minute or
    p-bar already in the database is kept, studies are copied only into a
    database with none, and an imported gamma CSV only for a symbol with no
    import. So running it twice copies nothing the second time. The local
    files are read, never changed. Returns what was copied, by kind.
    """
    from . import gamma

    home = _home(home)
    out: dict = {"home": str(home), "chains": 0, "gamma_days": 0, "breadth": 0, "pbars": 0,
                 "studies": 0, "gamma_imports": [], "errors": []}

    db_path = home / "chains.db"
    if db_path.exists():
        local = ChainStore(db_path, readonly=True)
        try:
            for key in local.instruments():
                have = {d for d, _, _ in pg.snapshot_index(key)}
                for day, _, provider in local.snapshot_index(key):
                    if day in have:
                        continue
                    chain = local.load(key, day)
                    if chain is not None:
                        pg.save(chain, provider or "unknown", day=day)
                        out["chains"] += 1
                done = pg.gamma_rows(key)
                for day, row in _optional(local.gamma_rows, key, default={}).items():
                    if day not in done:
                        pg.save_gamma(key, day, row)
                        out["gamma_days"] += 1
            with local._lock:
                samples = _optional(lambda: local._conn.execute(
                    "SELECT exchange, sampled_at, advancing, declining, net FROM breadth_sample").fetchall(),
                    default=[])
                stored = _optional(lambda: local._conn.execute("SELECT * FROM pbar").fetchall(), default=[])
            for exchange, at, adv, dec, net in samples:
                pg.save_breadth(exchange, adv, dec, net, when=datetime.fromisoformat(at))
                out["breadth"] += 1
            _copy_pbars(pg, stored, out)
        except Exception as exc:
            out["errors"].append(f"chains.db: {type(exc).__name__}: {exc}")
        finally:
            local.close()

    studies_file = home / "studies.json"
    if studies_file.exists():
        try:
            items = json.loads(studies_file.read_text()).get("studies") or []
            items = [s for s in items if isinstance(s, dict) and "id" in s and "script" in s]
            if items and not pg.load_studies():
                pg.save_studies(items)
                out["studies"] = len(items)
        except Exception as exc:
            out["errors"].append(f"studies.json: {type(exc).__name__}: {exc}")

    for symbol in gamma.SYMBOLS:
        csv_file = home / "gamma" / f"{symbol}.csv"
        if not csv_file.exists() or pg.load_gamma_import(symbol) is not None:
            continue
        try:
            pg.save_gamma_import(symbol, gamma.parse_csv(csv_file.read_text(encoding="utf-8")))
            out["gamma_imports"].append(symbol)
        except Exception as exc:
            out["errors"].append(f"gamma/{symbol}.csv: {type(exc).__name__}: {exc}")
    return out


def _optional(fn, *args, default):
    """``fn(*args)``, or ``default`` when the table is missing: an older
    local database lacks the newer ones."""
    try:
        return fn(*args)
    except sqlite3.OperationalError:
        return default


def _copy_pbars(pg, rows, out) -> None:
    """Stored SQLite p-bar rows (``SELECT *``, the column order of its
    schema) into ``pg``, keeping each one's first and last seen times."""
    have = {(r["symbol"], r["session"], r["side"], r["time"]) for r in pg.pbar_history(limit=1_000_000)}
    for r in rows:
        (symbol, session, side, bar_time, tip, ref, move, status, days, end_time, opp, opp_time,
         chance, chance_4h, opp_chance_4h, chance_4h_start, price, first_seen, last_seen) = r
        if (symbol, session, side, bar_time) in have:
            continue
        item = {"side": side, "time": bar_time, "tip": tip, "ref": ref, "move": move, "status": status,
                "days": days, "end_time": end_time, "opp": opp, "opp_time": opp_time, "chance": chance,
                "chance_4h": chance_4h, "opp_chance_4h": opp_chance_4h, "chance_4h_start": chance_4h_start}
        pg.save_pbars(symbol, session, [item], price=price, since=None,
                      seen_at=datetime.fromisoformat(last_seen))
        out["pbars"] += 1


def ensure_ready() -> dict | None:
    """At server start: connect, migrate, and the first time copy a local
    install in. Returns what was copied that time, else None. Blocking."""
    pg = pg_store()
    if pg is None or pg.get_meta(IMPORT_KEY) is not None:
        return None
    result = import_local(pg)
    pg.set_meta(IMPORT_KEY, {**result, "at": datetime.now(timezone.utc).isoformat()})
    return result


# --------------------------------------------------------------------- CLI


def _default(o):
    return o.isoformat() if isinstance(o, (date, datetime)) else str(o)


def main(argv: list[str] | None = None) -> int:
    import argparse

    from .config import load_dotenv

    load_dotenv()
    parser = argparse.ArgumentParser(prog="python -m gexdash.db", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="which store is in use and what it holds")
    imp = sub.add_parser("import-local", help="copy a local install's data into Postgres")
    imp.add_argument("--home", help="the local GEXDASH_HOME to read (default: GEXDASH_HOME, else ~/.gexdash)")
    args = parser.parse_args(argv)

    if args.cmd == "status":
        store = open_store()
        info = store.health()
        pg = pg_store()
        if pg is not None:
            info["local_import"] = pg.get_meta(IMPORT_KEY)
        print(json.dumps(info, indent=2, default=_default))
        return 0 if info.get("ok") else 1

    pg = pg_store()
    if pg is None:
        print(f"{URL_ENV} is not set: there is no Postgres database to copy into.", file=sys.stderr)
        return 2
    result = import_local(pg, args.home)
    pg.set_meta(IMPORT_KEY, {**result, "at": datetime.now(timezone.utc).isoformat()})
    print(json.dumps(result, indent=2, default=_default))
    return 1 if result["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
