"""Real vector index: pgvector with an HNSW index (used when PGVECTOR_DSN is set).

Same interface as vectorstore.VectorStore, real behaviour underneath:

  soft_delete -> DELETE FROM the table. The vector disappears from every query at once
                 (LOGICAL erasure), but its bytes stay as a dead heap tuple AND as an
                 element of the HNSW graph until VACUUM: real "ghost vectors".
  purge       -> VACUUM FULL (rewrites the table and rebuilds the HNSW index from the
                 live rows), or plain VACUUM with purge_mode="lazy" (pgvector then repairs
                 the graph in place).
  raw_scan    -> reads the table and HNSW index pages with pageinspect and searches for the
                 vector's exact float4 bytes, so it sees dead tuples and index elements.

The table lives in its own schema (vecstore) and the extensions in schema ext, so the
relational store's per-run reset of schema public does not touch them.
"""
import numpy as np

from .db import ensure_extension

PAGE = 8192


class PgVectorStore:
    kind = "pgvector"
    _last = None

    def __init__(self, dsn, dim=256, purge_mode="full"):
        import psycopg2
        if PgVectorStore._last is not None and not PgVectorStore._last.conn.closed:
            PgVectorStore._last.conn.close()
        # max_parallel_maintenance_workers=0: parallel index builds (CREATE INDEX, VACUUM FULL)
        # need more shared memory than Docker's default 64 MB /dev/shm
        self.conn = psycopg2.connect(dsn, options="-c lock_timeout=15000 -c max_parallel_maintenance_workers=0 "
                                                  "-c search_path=vecstore,ext,public")
        self.conn.autocommit = True                 # an external store: no shared transaction
        PgVectorStore._last = self
        self.dim, self.purge_mode = dim, purge_mode
        self._next, self._pending, self.rebuilds = 1, set(), 0
        cur = self.conn.cursor()
        ensure_extension(cur, "vector")
        ensure_extension(cur, "pageinspect")
        cur.execute("DROP SCHEMA IF EXISTS vecstore CASCADE; CREATE SCHEMA vecstore;")
        cur.execute(f"CREATE TABLE vecstore.items (id BIGINT PRIMARY KEY, emb ext.vector({dim}) NOT NULL)")
        cur.execute("CREATE INDEX items_hnsw ON vecstore.items USING hnsw (emb ext.vector_cosine_ops)")

    def _q(self, sql, params=()):
        cur = self.conn.cursor()
        cur.execute(sql, params)
        return cur.fetchall() if cur.description else []

    @staticmethod
    def _lit(vec):
        return "[" + ",".join(repr(float(x)) for x in np.asarray(vec, dtype=np.float32)) + "]"

    # ---- data ------------------------------------------------------------------------
    def bulk_load(self, ids, matrix):
        """Large loads: drop the HNSW index, COPY all vectors, build the index once."""
        import io
        cur = self.conn.cursor()
        cur.execute("DROP INDEX IF EXISTS vecstore.items_hnsw")
        buf = io.StringIO()
        for vid, v in zip(ids, matrix):
            buf.write(f"{int(vid)}\t[{','.join(repr(float(x)) for x in v)}]\n")
        buf.seek(0)
        cur.copy_expert("COPY vecstore.items (id, emb) FROM STDIN", buf)
        # single-process build: a parallel build needs more shared memory than Docker's
        # default /dev/shm (64 MB) allows
        cur.execute("SET maintenance_work_mem = '512MB'")
        cur.execute("SET max_parallel_maintenance_workers = 0")
        cur.execute("CREATE INDEX items_hnsw ON vecstore.items USING hnsw (emb ext.vector_cosine_ops)")
        cur.execute("RESET maintenance_work_mem")
        cur.execute("RESET max_parallel_maintenance_workers")
        self._next = max(int(i) for i in ids) + 1 if len(ids) else self._next

    def add(self, vec):
        vid = self._next
        self._next += 1
        self._q("INSERT INTO vecstore.items (id, emb) VALUES (%s, %s::ext.vector)",
                (vid, self._lit(vec)))
        return vid

    def get(self, vid):
        rows = self._q("SELECT emb::text FROM vecstore.items WHERE id = %s", (vid,))
        if not rows:
            raise KeyError(vid)
        return np.array([float(x) for x in rows[0][0].strip("[]").split(",")], dtype=np.float32)

    def search(self, q, k=5):
        """Top-k live hits as (id, cosine similarity), through the HNSW index."""
        lit = self._lit(q)
        return [(int(i), float(s)) for i, s in self._q(
            "SELECT id, 1 - (emb <=> %s::ext.vector) FROM vecstore.items "
            "ORDER BY emb <=> %s::ext.vector LIMIT %s", (lit, lit, k))]

    def exact_search(self, q, k=5):
        """Same query without the index (ground truth for recall)."""
        cur = self.conn.cursor()
        cur.execute("BEGIN; SET LOCAL enable_indexscan = off;")
        lit = self._lit(q)
        cur.execute("SELECT id FROM vecstore.items ORDER BY emb <=> %s::ext.vector LIMIT %s", (lit, k))
        out = [int(r[0]) for r in cur.fetchall()]
        cur.execute("COMMIT")
        return out

    # ---- deletion ----------------------------------------------------------------------
    def soft_delete(self, ids):
        ids = [int(i) for i in ids]
        if ids:
            self._q("DELETE FROM vecstore.items WHERE id = ANY(%s)", (ids,))
            self._pending.update(ids)

    def purge(self, ids):
        ids = {int(i) for i in ids}
        if not ids:
            return 0
        self._q("DELETE FROM vecstore.items WHERE id = ANY(%s)", (list(ids),))   # idempotent
        self._q("VACUUM FULL vecstore.items" if self.purge_mode == "full"
                else "VACUUM vecstore.items")
        self._pending -= ids
        self.rebuilds += 1
        return len(ids)

    hard_delete = purge

    # ---- probes ------------------------------------------------------------------------
    def contains_live(self, vid):
        return bool(self._q("SELECT 1 FROM vecstore.items WHERE id = %s", (vid,)))

    def _pages(self, rel):
        n = self._q("SELECT pg_relation_size(%s)", (rel,))[0][0] // PAGE
        if not n:
            return []
        return [bytes(p) for (p,) in self._q(
            "SELECT get_raw_page(%s, b::int) FROM generate_series(0, %s) b", (rel, n - 1))]

    def contains_raw_many(self, vids):
        """{vid: is any heap tuple (live or dead, not yet pruned) still holding this id?}
        One pass over the heap for the whole batch."""
        vids = [int(v) for v in vids]
        n = self._q("SELECT pg_relation_size('vecstore.items')")[0][0] // PAGE
        if not n or not vids:
            return {v: False for v in vids}
        rows = self._q("SELECT h.t_data FROM generate_series(0, %s) b, "
                       "heap_page_items(get_raw_page('vecstore.items', b::int)) h "
                       "WHERE h.lp_flags = 1 AND h.t_data IS NOT NULL", (n - 1,))
        stored = {int.from_bytes(bytes(r[0])[:8], "little") for r in rows}
        return {v: v in stored for v in vids}

    def contains_raw(self, vid):
        return self.contains_raw_many([vid])[int(vid)]

    @staticmethod
    def _floats(page):
        with np.errstate(invalid="ignore", over="ignore"):
            arr = np.frombuffer(page, dtype=np.float32).astype(np.float32)
            arr[~np.isfinite(arr) | (np.abs(arr) > 1e6)] = 0.0   # header bytes, not floats
        return arr

    def raw_scan_many(self, qs, thr=0.999):
        """{key: [locations]} for a whole batch of vectors, reading every table and index
        page ONCE. Per page, every window of the page's float32 values is compared with
        every vector in one matrix product; same matching rule as _present."""
        keys = [k for k, q in qs.items() if q is not None]
        hits = {k: [] for k in qs}
        if not keys:
            return hits
        Q = np.stack([np.asarray(qs[k], dtype=np.float32) for k in keys])
        Q /= np.maximum(np.linalg.norm(Q, axis=1, keepdims=True), 1e-12)
        m = Q.shape[1]
        for label, rel in (("heap", "vecstore.items"), ("hnsw", "vecstore.items_hnsw")):
            for i, page in enumerate(self._pages(rel)):
                arr = self._floats(page)
                if len(arr) < m:
                    continue
                win = np.ascontiguousarray(np.lib.stride_tricks.sliding_window_view(arr, m))
                sq = np.concatenate(([0.0], np.cumsum(arr.astype(np.float64) ** 2)))
                norms = np.sqrt(np.maximum(sq[m:] - sq[:-m], 0.0)).astype(np.float32)
                with np.errstate(invalid="ignore", divide="ignore", over="ignore"):
                    cos = (win @ Q.T) / norms[:, None]
                ok = (norms > 1e-6)[:, None] & (cos >= thr)
                for j in np.flatnonzero(ok.any(axis=0)):
                    hits[keys[j]].append(f"{label}:{i}")
        return hits

    @staticmethod
    def _present(page, q, thr=0.999):
        """Reference (one vector, one page) version of the rule used by raw_scan_many;
        kept for the equivalence test. Does the page hold (a rescaled copy of) vector q?

        Byte matching is not enough: for vector_cosine_ops the HNSW index stores the
        vector re-normalised by pgvector, and for ~25% of vectors (measured) not a single
        float is bit-identical to the table copy. So the page is read as float32 values
        and q is slid along it; a window with cosine >= thr is a copy. Stored values sit
        at 4-byte-aligned offsets inside index and heap tuples."""
        with np.errstate(invalid="ignore", over="ignore"):
            arr = np.frombuffer(page, dtype=np.float32).astype(np.float64)
            arr[~np.isfinite(arr) | (np.abs(arr) > 1e6)] = 0.0   # header bytes, not floats
        qv = np.asarray(q, dtype=np.float64)
        m = len(qv)
        if len(arr) < m:
            return False
        dots = np.correlate(arr, qv, mode="valid")
        sq = np.concatenate(([0.0], np.cumsum(arr * arr)))
        norms = np.sqrt(np.maximum(sq[m:] - sq[:-m], 0.0)) * np.linalg.norm(qv)
        cos = np.divide(dots, norms, out=np.zeros_like(dots), where=norms > 1e-12)
        return bool((cos >= thr).any())

    def raw_scan(self, q, thr=0.999):
        """Locations ('heap:N' / 'hnsw:N') whose raw pages still hold the vector."""
        return self.raw_scan_many({0: q}, thr)[0]

    def dump(self, limit=300):
        rows = self._q("SELECT id, emb::text FROM vecstore.items ORDER BY id LIMIT %s", (limit,))
        live = [{"vector_id": int(i), "status": "live",
                 "first_4_values": [round(float(x), 3) for x in t.strip("[]").split(",")[:4]]}
                for i, t in rows]
        return [{"vector_id": i, "status": "tombstoned (bytes still stored)",
                 "first_4_values": []} for i in sorted(self._pending)] + live

    def stats(self):
        live = self._q("SELECT COUNT(*) FROM vecstore.items")[0][0]
        return {"stored": live + len(self._pending), "tombstoned": len(self._pending)}
