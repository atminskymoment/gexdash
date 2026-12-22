"""The Postgres store: everything gexdash keeps, in one database.

The same interface as :class:`store.ChainStore` (option-chain snapshots,
net gamma per day, breadth samples, p-bars), plus what the SQLite build keeps
in files: user studies and imported gamma history. ``db.open_store`` returns
one of these when ``GEXDASH_DATABASE_URL`` is set.

Tables (:data:`MIGRATIONS`):

``chain_snapshot`` / ``chain_contract``
    One snapshot per instrument per day, and one row per contract in it: the
    day's open interest by expiry, strike and side, with IV and volume.
    Schwab serves no past open interest, so these rows are the only history
    of it there is. ``daily_open_interest`` is the two joined, for queries.
``gamma_daily``
    Net gamma per snapshot, derived from the contracts and recomputed when
    missing (``gamma.recorded``).
``breadth_sample``
    Advancing and declining issues, one row per exchange per minute.
``pbar``
    Every p-bar a scan or chart found, kept after it closes, expires or is
    withdrawn (``store.WITHDRAWN``).
``study``, ``gamma_import`` / ``gamma_import_day``
    User studies, and the gamma history a reader imported.
``app_meta``
    Small facts about the database itself, such as what was copied in from
    a local install (``db.import_local``).

Times are ``timestamptz`` and come back in UTC, in the same ISO forms the
SQLite store returns, so callers cannot tell the stores apart.
"""

from __future__ import annotations

import copy
import threading
from collections import OrderedDict
from datetime import date, datetime, timezone

import numpy as np

from .chain import OptionChain, build_chain
from .instruments import Instrument, resolve as get_instrument
from .store import MIN_OI_COVERAGE, PBAR_FIELDS, WITHDRAWN, oi_coverage, pbar_row, snapshot_day

__all__ = ["MIGRATIONS", "PgStore"]

#: Applied in order, each once, recorded in ``schema_migration``. Never edit
#: one that has shipped: add the next.
MIGRATIONS: list[tuple[int, str]] = [
    (1, """
CREATE TABLE chain_snapshot (
    id                 bigserial PRIMARY KEY,
    instrument         text NOT NULL,
    snapshot_day       date NOT NULL,
    fetched_at         timestamptz NOT NULL,
    spot               double precision NOT NULL,
    oi_asof            date,
    provider           text,
    contracts          integer NOT NULL,
    oi_coverage        double precision NOT NULL,
    has_provider_delta boolean NOT NULL DEFAULT false,
    has_provider_gamma boolean NOT NULL DEFAULT false,
    meta               jsonb NOT NULL DEFAULT '{}'::jsonb,
    UNIQUE (instrument, snapshot_day)
);

CREATE TABLE chain_contract (
    snapshot_id    bigint NOT NULL REFERENCES chain_snapshot (id) ON DELETE CASCADE,
    seq            integer NOT NULL,
    expiry         timestamp NOT NULL,
    strike         double precision NOT NULL,
    option_right   smallint NOT NULL CHECK (option_right IN (-1, 1)),
    iv             double precision,
    open_interest  double precision,
    volume         double precision,
    provider_delta double precision,
    provider_gamma double precision,
    PRIMARY KEY (snapshot_id, seq)
);
CREATE INDEX chain_contract_by_strike ON chain_contract (snapshot_id, expiry, strike);

COMMENT ON COLUMN chain_contract.expiry IS 'UTC, settlement time included';
COMMENT ON COLUMN chain_contract.option_right IS '+1 call, -1 put';

CREATE VIEW daily_open_interest AS
SELECT s.instrument, s.snapshot_day, s.fetched_at, s.oi_asof, s.provider,
       c.expiry, c.strike, CASE c.option_right WHEN 1 THEN 'C' ELSE 'P' END AS option_right,
       c.open_interest, c.volume, c.iv
FROM chain_snapshot s JOIN chain_contract c ON c.snapshot_id = s.id;

CREATE TABLE gamma_daily (
    instrument   text NOT NULL,
    snapshot_day date NOT NULL,
    fetched_at   timestamptz NOT NULL,
    method       text NOT NULL,
    session      date NOT NULL,
    spot         double precision NOT NULL,
    gex          double precision,
    PRIMARY KEY (instrument, snapshot_day)
);

CREATE TABLE breadth_sample (
    exchange   text NOT NULL,
    sampled_at timestamptz NOT NULL,
    advancing  double precision,
    declining  double precision,
    net        double precision,
    PRIMARY KEY (exchange, sampled_at)
);

CREATE TABLE pbar (
    symbol          text NOT NULL,
    session         text NOT NULL,
    side            text NOT NULL CHECK (side IN ('up', 'down')),
    bar_time        timestamptz NOT NULL,
    tip             double precision NOT NULL,
    ref             double precision NOT NULL,
    move            double precision NOT NULL,
    status          text NOT NULL,
    days            integer,
    end_time        timestamptz,
    opp             double precision,
    opp_time        timestamptz,
    chance          double precision,
    chance_4h       double precision,
    opp_chance_4h   double precision,
    chance_4h_start double precision,
    price           double precision,
    first_seen      timestamptz NOT NULL,
    last_seen       timestamptz NOT NULL,
    PRIMARY KEY (symbol, session, side, bar_time)
);
CREATE INDEX pbar_by_status ON pbar (status, symbol);

CREATE TABLE study (
    id       text PRIMARY KEY,
    position integer NOT NULL,
    body     jsonb NOT NULL
);

CREATE TABLE gamma_import (
    symbol      text PRIMARY KEY,
    label       text NOT NULL,
    imported_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE gamma_import_day (
    symbol text NOT NULL REFERENCES gamma_import (symbol) ON DELETE CASCADE,
    day    date NOT NULL,
    gex    double precision NOT NULL,
    price  double precision,
    PRIMARY KEY (symbol, day)
);

CREATE TABLE app_meta (
    key        text PRIMARY KEY,
    value      jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
"""),
]

#: Any number, the same in every process: migrations take this advisory lock,
#: so two servers starting together do not both apply one.
_MIGRATION_LOCK = 0x6765786461736801

#: Chains kept decoded in memory, by snapshot id. Every exposure request and
#: every stream tick reads the newest chain, and SPX has ~17,000 contracts.
_CHAIN_CACHE = 16

_UTC = timezone.utc


def _aware(at: datetime) -> datetime:
    """``at`` in UTC; a naive time is taken as UTC already."""
    return at.replace(tzinfo=_UTC) if at.tzinfo is None else at.astimezone(_UTC)


def _iso(at: datetime | None) -> str | None:
    """A ``timestamptz`` as the SQLite store writes an aware time."""
    return None if at is None else at.astimezone(_UTC).isoformat()


def _bar_iso(at: datetime | None) -> str | None:
    """A bar time as ``pbars.find`` writes one: naive UTC, to the second."""
    return None if at is None else at.astimezone(_UTC).replace(tzinfo=None).isoformat(timespec="seconds")


def _bar_ts(text: str | None) -> datetime | None:
    return None if text is None else _aware(datetime.fromisoformat(text))


class PgStore:
    """Every stored thing in Postgres, through a small connection pool.

    Thread-safe: the server calls it from its worker threads. ``schema`` puts
    every table in that schema rather than ``public`` (the tests use one per
    test); it is created if missing.
    """

    backend = "postgres"

    def __init__(self, url: str, *, schema: str | None = None, min_size: int = 1, max_size: int = 8,
                 timeout: float = 30.0) -> None:
        from psycopg_pool import ConnectionPool

        self.url = url
        self.schema = schema

        def configure(conn) -> None:
            conn.execute("SET TIME ZONE 'UTC'")
            if schema:
                conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
                conn.execute(f'SET search_path TO "{schema}"')

        self.pool = ConnectionPool(
            url, min_size=min_size, max_size=max_size, open=False, timeout=timeout,
            kwargs={"autocommit": True}, configure=configure, check=ConnectionPool.check_connection,
            name="gexdash",
        )
        self.pool.open(wait=True, timeout=timeout)
        self._chains: OrderedDict[int, tuple[datetime, OptionChain]] = OrderedDict()
        self._chains_lock = threading.Lock()
        self.migrate()

    def close(self) -> None:
        self.pool.close()

    def migrate(self) -> list[int]:
        """Apply the migrations not yet applied; return their numbers."""
        applied = []
        with self.pool.connection() as conn, conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (_MIGRATION_LOCK,))
            conn.execute("CREATE TABLE IF NOT EXISTS schema_migration ("
                         "version integer PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())")
            done = {r[0] for r in conn.execute("SELECT version FROM schema_migration")}
            for version, sql in MIGRATIONS:
                if version not in done:
                    conn.execute(sql)
                    conn.execute("INSERT INTO schema_migration (version) VALUES (%s)", (version,))
                    applied.append(version)
        return applied

    def health(self) -> dict:
        """Which store this is, whether it answers, and how much it holds."""
        from .db import redact

        out = {"backend": self.backend, "url": redact(self.url)}
        try:
            with self.pool.connection() as conn:
                out["server_version"] = conn.execute("SHOW server_version").fetchone()[0]
                out["schema_version"] = conn.execute("SELECT max(version) FROM schema_migration").fetchone()[0]
                out["chain_snapshots"] = conn.execute("SELECT count(*) FROM chain_snapshot").fetchone()[0]
                out["pbars"] = conn.execute("SELECT count(*) FROM pbar").fetchone()[0]
            out["ok"] = True
        except Exception as exc:          # health reports; it never raises
            out.update(ok=False, error=f"{type(exc).__name__}: {str(exc)[:200]}")
        return out

    # ------------------------------------------------------------- chains

    def save(self, chain: OptionChain, provider: str, day: date | None = None) -> None:
        """Store a chain as the snapshot for ``day`` (default
        :func:`store.snapshot_day`), replacing any snapshot for it."""
        from psycopg.types.json import Jsonb

        if day is None:
            day = snapshot_day(self, chain)
        n = len(chain)
        expiry = chain.expiry.astype("datetime64[s]").astype(object)
        delta, gamma = chain.provider_delta, chain.provider_gamma
        with self.pool.connection() as conn, conn.transaction():
            conn.execute("DELETE FROM chain_snapshot WHERE instrument = %s AND snapshot_day = %s",
                         (chain.instrument.key, day))
            sid = conn.execute(
                "INSERT INTO chain_snapshot (instrument, snapshot_day, fetched_at, spot, oi_asof, provider, "
                "contracts, oi_coverage, has_provider_delta, has_provider_gamma, meta) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (chain.instrument.key, day, _aware(chain.asof), float(chain.spot), chain.oi_asof, provider,
                 n, oi_coverage(chain), delta is not None, gamma is not None, Jsonb(chain.meta)),
            ).fetchone()[0]
            with conn.cursor() as cur, cur.copy(
                "COPY chain_contract (snapshot_id, seq, expiry, strike, option_right, iv, open_interest, "
                "volume, provider_delta, provider_gamma) FROM STDIN"
            ) as cp:
                for i in range(n):
                    cp.write_row((
                        sid, i, expiry[i], float(chain.strike[i]), 1 if chain.right[i] > 0 else -1,
                        float(chain.iv[i]), float(chain.open_interest[i]), float(chain.volume[i]),
                        None if delta is None else float(delta[i]), None if gamma is None else float(gamma[i]),
                    ))

    def load(self, instrument: Instrument | str, day: date | None = None) -> OptionChain | None:
        """The snapshot for ``day``, or the newest one when ``day`` is None;
        None if there is none. As :meth:`store.ChainStore.load`."""
        key = instrument if isinstance(instrument, str) else instrument.key
        with self.pool.connection() as conn:
            head = conn.execute(
                "SELECT id, fetched_at, spot, oi_asof, meta, has_provider_delta, has_provider_gamma "
                "FROM chain_snapshot WHERE instrument = %s"
                + (" AND snapshot_day = %s" if day is not None else "")
                + " ORDER BY snapshot_day DESC LIMIT 1",
                (key, day) if day is not None else (key,),
            ).fetchone()
            if head is None:
                return None
            sid, fetched_at = head[0], head[1]
            with self._chains_lock:
                hit = self._chains.get(sid)
                if hit is not None and hit[0] == fetched_at:
                    self._chains.move_to_end(sid)
                    return _copy_chain(hit[1])
            rows = conn.execute(
                "SELECT expiry, strike, option_right, iv, open_interest, volume, provider_delta, provider_gamma "
                "FROM chain_contract WHERE snapshot_id = %s ORDER BY seq", (sid,),
            ).fetchall()
        chain = build_chain(
            get_instrument(key), head[2],
            [{"strike": r[1], "expiry": np.datetime64(r[0], "s"), "right": r[2], "iv": r[3],
              "open_interest": r[4], "volume": r[5]} for r in rows],
            asof=_aware(fetched_at), oi_asof=head[3], meta=head[4] or {},
        )
        if head[5]:
            chain.provider_delta = np.array([r[6] for r in rows], dtype=float)
        if head[6]:
            chain.provider_gamma = np.array([r[7] for r in rows], dtype=float)
        with self._chains_lock:
            self._chains[sid] = (fetched_at, chain)
            while len(self._chains) > _CHAIN_CACHE:
                self._chains.popitem(last=False)
        return _copy_chain(chain)

    def load_usable(self, instrument: Instrument | str, *, max_lookback: int = 10) -> OptionChain | None:
        """The newest of the last ``max_lookback`` snapshots that carries open
        interest. As :meth:`store.ChainStore.load_usable`."""
        key = instrument if isinstance(instrument, str) else instrument.key
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT snapshot_day FROM (SELECT snapshot_day, oi_coverage FROM chain_snapshot "
                "WHERE instrument = %s ORDER BY snapshot_day DESC LIMIT %s) recent "
                "WHERE oi_coverage >= %s ORDER BY snapshot_day DESC LIMIT 1",
                (key, max_lookback, MIN_OI_COVERAGE),
            ).fetchone()
        return self.load(key, row[0]) if row else None

    def snapshot_days(self, instrument: Instrument | str) -> list[date]:
        """Days with a stored snapshot, newest first."""
        key = instrument if isinstance(instrument, str) else instrument.key
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT snapshot_day FROM chain_snapshot WHERE instrument = %s "
                                "ORDER BY snapshot_day DESC", (key,)).fetchall()
        return [r[0] for r in rows]

    def snapshot_index(self, key: str) -> list[tuple[date, str, str | None]]:
        """(snapshot day, fetched_at, provider) of every snapshot, oldest first."""
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT snapshot_day, fetched_at, provider FROM chain_snapshot "
                                "WHERE instrument = %s ORDER BY snapshot_day", (key,)).fetchall()
        return [(d, _iso(f), p) for d, f, p in rows]

    def instruments(self) -> list[str]:
        """Every instrument with a stored snapshot."""
        with self.pool.connection() as conn:
            return [r[0] for r in conn.execute("SELECT DISTINCT instrument FROM chain_snapshot ORDER BY 1")]

    # -------------------------------------------------------- net gamma

    def gamma_rows(self, key: str) -> dict[date, dict]:
        """Stored net gamma by snapshot day. As :meth:`store.ChainStore.gamma_rows`."""
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT snapshot_day, fetched_at, method, session, spot, gex FROM gamma_daily "
                                "WHERE instrument = %s", (key,)).fetchall()
        return {r[0]: {"fetched_at": _iso(r[1]), "method": r[2], "session": r[3].isoformat(),
                       "spot": r[4], "gex": r[5]} for r in rows}

    def save_gamma(self, key: str, day: date, row: dict) -> None:
        """Store one snapshot's net gamma, replacing any earlier result."""
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO gamma_daily (instrument, snapshot_day, fetched_at, method, session, spot, gex) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (instrument, snapshot_day) DO UPDATE SET "
                "fetched_at = excluded.fetched_at, method = excluded.method, session = excluded.session, "
                "spot = excluded.spot, gex = excluded.gex",
                (key, day, _aware(datetime.fromisoformat(row["fetched_at"])), row["method"],
                 date.fromisoformat(row["session"]), row["spot"], row["gex"]),
            )

    # ---------------------------------------------------------- breadth

    def save_breadth(self, exchange: str, advancing, declining, net, when: datetime | None = None) -> None:
        """Record one A/D sample, keyed to the minute of ``when`` (default now)."""
        bucket = _aware(when or datetime.now(_UTC)).replace(second=0, microsecond=0)
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO breadth_sample (exchange, sampled_at, advancing, declining, net) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (exchange, sampled_at) DO UPDATE SET "
                "advancing = excluded.advancing, declining = excluded.declining, net = excluded.net",
                (exchange, bucket, advancing, declining, net),
            )

    def breadth_history(self, exchange: str, limit: int = 240) -> list[dict]:
        """Most recent samples, oldest first."""
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT sampled_at, advancing, declining, net FROM breadth_sample "
                                "WHERE exchange = %s ORDER BY sampled_at DESC LIMIT %s", (exchange, limit)).fetchall()
        return [{"t": _iso(r[0]), "advancing": r[1], "declining": r[2], "net": r[3]} for r in reversed(rows)]

    # ----------------------------------------------------------- p-bars

    def save_pbars(self, symbol: str, session: str, items: list[dict], *, price: float | None,
                   since: str | None, seen_at: datetime | None = None) -> None:
        """Record what ``pbars.find`` found. As :meth:`store.ChainStore.save_pbars`."""
        seen = _aware(seen_at or datetime.now(_UTC))
        rows = [pbar_row(symbol, session, it, price) for it in items]
        cols = PBAR_FIELDS[:-2]
        times = ("time", "end_time", "opp_time")
        sql = (f"INSERT INTO pbar ({', '.join(c if c != 'time' else 'bar_time' for c in cols)}, first_seen, last_seen) "
               f"VALUES ({', '.join(['%s'] * (len(cols) + 2))}) "
               "ON CONFLICT (symbol, session, side, bar_time) DO UPDATE SET "
               + ", ".join(f"{c} = excluded.{c}" for c in cols[4:]) + ", last_seen = excluded.last_seen")
        with self.pool.connection() as conn, conn.transaction():
            with conn.cursor() as cur:
                cur.executemany(sql, [(*(_bar_ts(r[c]) if c in times else r[c] for c in cols), seen, seen)
                                      for r in rows])
            if since is not None:
                found = {(r["side"], _bar_ts(r["time"])) for r in rows}
                open_ = conn.execute("SELECT side, bar_time FROM pbar WHERE symbol = %s AND session = %s "
                                     "AND status = 'open' AND bar_time >= %s",
                                     (symbol, session, _bar_ts(since))).fetchall()
                for side, bar_time in open_:
                    if (side, bar_time) not in found:
                        conn.execute("UPDATE pbar SET status = %s, last_seen = %s WHERE symbol = %s "
                                     "AND session = %s AND side = %s AND bar_time = %s",
                                     (WITHDRAWN, seen, symbol, session, side, bar_time))

    def pbar_history(self, symbol: str | None = None, *, session: str | None = None,
                     status: str | None = None, since: str | None = None, limit: int = 500) -> list[dict]:
        """Stored p-bars, newest bar first. As :meth:`store.ChainStore.pbar_history`."""
        where, args = [], []
        for col, val in (("symbol", symbol), ("session", session), ("status", status)):
            if val is not None:
                where.append(f"{col} = %s")
                args.append(val)
        if since is not None:
            where.append("bar_time >= %s")
            args.append(_bar_ts(since))
        sql = (f"SELECT symbol, session, side, bar_time, {', '.join(PBAR_FIELDS[4:])} FROM pbar"
               + (f" WHERE {' AND '.join(where)}" if where else "") + " ORDER BY bar_time DESC LIMIT %s")
        with self.pool.connection() as conn:
            rows = conn.execute(sql, (*args, limit)).fetchall()
        out = []
        for r in rows:
            d = dict(zip(PBAR_FIELDS, r))
            for k in ("time", "end_time", "opp_time"):
                d[k] = _bar_iso(d[k])
            d["first_seen"], d["last_seen"] = _iso(d["first_seen"]), _iso(d["last_seen"])
            out.append(d)
        return out

    # ---------------------------------------------------------- studies

    def load_studies(self) -> list[dict]:
        """Every saved study, in order (studies.py)."""
        with self.pool.connection() as conn:
            return [r[0] for r in conn.execute("SELECT body FROM study ORDER BY position")]

    def save_studies(self, items: list[dict]) -> None:
        """Replace the saved studies with ``items``, in that order."""
        from psycopg.types.json import Jsonb

        with self.pool.connection() as conn, conn.transaction():
            conn.execute("DELETE FROM study")
            with conn.cursor() as cur:
                cur.executemany("INSERT INTO study (id, position, body) VALUES (%s, %s, %s)",
                                [(s["id"], n, Jsonb(s)) for n, s in enumerate(items)])

    # --------------------------------------------- imported gamma history

    def save_gamma_import(self, symbol: str, parsed: dict) -> None:
        """Make ``parsed`` (``gamma.parse_csv``) ``symbol``'s imported history,
        replacing the previous one whole."""
        with self.pool.connection() as conn, conn.transaction():
            conn.execute("DELETE FROM gamma_import WHERE symbol = %s", (symbol,))
            conn.execute("INSERT INTO gamma_import (symbol, label) VALUES (%s, %s)", (symbol, parsed["label"]))
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO gamma_import_day (symbol, day, gex, price) VALUES (%s, %s, %s, %s)",
                    [(symbol, date.fromisoformat(d), g, p)
                     for d, g, p in zip(parsed["date"], parsed["gex"], parsed["price"])])

    def load_gamma_import(self, symbol: str) -> dict | None:
        """The imported series, as ``gamma.parse_csv`` gives it, or None."""
        with self.pool.connection() as conn:
            head = conn.execute("SELECT label FROM gamma_import WHERE symbol = %s", (symbol,)).fetchone()
            if head is None:
                return None
            rows = conn.execute("SELECT day, gex, price FROM gamma_import_day WHERE symbol = %s ORDER BY day",
                                (symbol,)).fetchall()
        return {"label": head[0], "date": [r[0].isoformat() for r in rows],
                "gex": [r[1] for r in rows], "price": [r[2] for r in rows]}

    # ------------------------------------------------------------- meta

    def get_meta(self, key: str):
        with self.pool.connection() as conn:
            row = conn.execute("SELECT value FROM app_meta WHERE key = %s", (key,)).fetchone()
        return None if row is None else row[0]

    def set_meta(self, key: str, value) -> None:
        from psycopg.types.json import Jsonb

        with self.pool.connection() as conn:
            conn.execute("INSERT INTO app_meta (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE "
                         "SET value = excluded.value, updated_at = now()", (key, Jsonb(value)))


def _copy_chain(chain: OptionChain) -> OptionChain:
    """A chain callers may change. ``CachedProvider`` writes into ``meta``;
    the arrays are only ever replaced, never written into."""
    from dataclasses import replace

    return replace(chain, meta=copy.deepcopy(chain.meta))
