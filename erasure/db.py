"""Relational layer. Uses PostgreSQL (psycopg2) when PG_DSN is set, otherwise an
in-memory SQLite database so the demo runs with zero setup.

All SQL in the project is written with `?` placeholders; they are converted to `%s`
for PostgreSQL here.
"""
import os
import re
import sqlite3
from pathlib import Path

SCHEMA_FILE = Path(__file__).with_name("schema.sql")
APP_NAME = "erasure-engine"   # shown in pg_stat_activity, so blockers can be identified


class DatabaseBusy(RuntimeError):
    """Another session holds locks on the demo tables, so they cannot be rebuilt."""


def _blockers(dsn_conn):
    """Readable list of the other sessions connected to this database."""
    cur = dsn_conn.cursor()
    cur.execute("SELECT pid, COALESCE(NULLIF(application_name, ''), 'unknown program'), state, "
                "EXTRACT(EPOCH FROM now() - COALESCE(xact_start, state_change))::int "
                "FROM pg_stat_activity WHERE datname = current_database() "
                "AND pid <> pg_backend_pid() AND state <> 'idle' ORDER BY 4 DESC")
    return [f"pid {p} ({a}, {s} for {sec // 60} min {sec % 60} s)" for p, a, s, sec in cur.fetchall()]


def ensure_extension(cur, name):
    """Install a PostgreSQL extension in schema `ext` (moving it there if it already lives
    elsewhere), so that resetting schema public never drops it."""
    cur.execute("CREATE SCHEMA IF NOT EXISTS ext")
    cur.execute("SELECT n.nspname FROM pg_extension e JOIN pg_namespace n "
                "ON n.oid = e.extnamespace WHERE e.extname = %s", (name,))
    row = cur.fetchone()
    if row is None:
        cur.execute(f"CREATE EXTENSION {name} SCHEMA ext")
    elif row[0] != "ext":
        cur.execute(f"ALTER EXTENSION {name} SET SCHEMA ext")


class RelDB:
    _open_pg = []   # PostgreSQL connections opened by this process (see init_schema)

    def __init__(self, dsn=None, local=False):
        dsn = None if local else (dsn or os.getenv("PG_DSN"))
        if dsn:
            try:
                import psycopg2  # noqa: F401
            except ImportError as e:
                raise RuntimeError("PG_DSN is set but psycopg2 is not installed: "
                                   "pip install psycopg2-binary") from e
            import psycopg2
            self.kind = "postgres"
            # fail with an error instead of waiting forever on a lock
            self.conn = psycopg2.connect(dsn, application_name=APP_NAME,
                                         options="-c lock_timeout=15000 -c max_parallel_maintenance_workers=0 "
                                                 "-c search_path=public,ext")
            RelDB._open_pg.append(self)
        else:
            self.kind = "sqlite"
            # used from the demo server's worker threads, one at a time (app._WORK)
            self.conn = sqlite3.connect(":memory:", check_same_thread=False)
            self.conn.execute("PRAGMA foreign_keys = ON")
            # Plain SQLite leaves deleted bytes in the file; some Linux builds (e.g. Ubuntu) switch
            # secure_delete on by default. Pin it OFF so the baselines behave the same everywhere.
            self.conn.execute("PRAGMA secure_delete = OFF")

    # ---- helpers -------------------------------------------------------------
    def _sql(self, sql):
        return sql.replace("?", "%s") if self.kind == "postgres" else sql

    def _params(self, params):
        if self.kind != "postgres":
            return tuple(params)
        import psycopg2
        return tuple(psycopg2.Binary(p) if isinstance(p, (bytes, bytearray)) else p
                     for p in params)

    def execute(self, sql, params=()):
        cur = self.conn.cursor()
        cur.execute(self._sql(sql), self._params(params))
        return cur

    def query(self, sql, params=()):
        cur = self.execute(sql, params)
        cols = [d[0] for d in cur.description]
        return [{c: (bytes(v) if isinstance(v, memoryview) else v) for c, v in zip(cols, row)}
                for row in cur.fetchall()]

    def insert(self, sql, params=()):
        """INSERT ... RETURNING <id>; returns the generated id."""
        return self.execute(sql, params).fetchone()[0]

    def commit(self):
        self.conn.commit()

    def rollback(self):
        self.conn.rollback()

    def maintenance(self, sql):
        """Run a statement that cannot run inside a transaction (VACUUM)."""
        self.conn.commit()
        if self.kind == "postgres":
            self.conn.autocommit = True
            try:
                self.conn.cursor().execute(sql)
            finally:
                self.conn.autocommit = False
        else:
            self.conn.execute(sql)

    def raw_bytes(self):
        """SQLite only: the complete database image, including free pages and the unused
        space inside pages, i.e. exactly what a forensic read of the file would see."""
        assert self.kind == "sqlite"
        self.conn.commit()
        return self.conn.serialize()

    # ---- schema --------------------------------------------------------------
    def init_schema(self, reset=False):
        ddl = SCHEMA_FILE.read_text()
        if self.kind == "postgres":
            cur = self.conn.cursor()
            if reset:
                # Every world shares the one 'public' schema, so an older world's open
                # transaction would block the DROP: close this process's other connections.
                for other in RelDB._open_pg:
                    if other is not self and not other.conn.closed:
                        other.conn.close()
                RelDB._open_pg = [self]
                import psycopg2
                try:
                    cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
                except psycopg2.errors.LockNotAvailable:
                    self.conn.rollback()
                    who = _blockers(self.conn)
                    raise DatabaseBusy(
                        "The database is in use by another program, so the demo data cannot be "
                        "rebuilt. Most likely an older copy of app.py or a test run is still open: "
                        "stop it (Ctrl+C in its terminal) and try again. Sessions holding it: "
                        + ("; ".join(who) or "none listed")) from None
            cur.execute(ddl)
            # keep scratch payloads uncompressed so byte-level probes see exactly what is stored
            cur.execute("ALTER TABLE erasure_scratch ALTER COLUMN payload SET STORAGE EXTERNAL")
        else:
            ddl = ddl.replace("BIGSERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT")
            ddl = ddl.replace("TIMESTAMPTZ", "TEXT")
            ddl = re.sub(r"NUMERIC\(\d+,\s*\d+\)", "REAL", ddl)
            ddl = ddl.replace("BYTEA", "BLOB")
            self.conn.executescript(ddl)
        self.conn.commit()
