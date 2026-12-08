"""Vector index with two deletion modes, so the difference is observable.

This is a brute-force (exact cosine) stand-in for an HNSW index. The behaviour that
matters for the project is the same as in real HNSW libraries:

  * soft_delete  -> the vector is only *marked* deleted and skipped at query time,
                    but its bytes stay in storage (what hnswlib.mark_deleted and most
                    vector DBs do until the index is rebuilt). This is the engine's
                    LOGICAL erasure step: the vector is no longer retrievable.
  * purge        -> the bytes are overwritten with zeros and the index is rebuilt
                    without the rows (physical removal + index repair). The cost is
                    proportional to the index size, not to the number of rows removed,
                    which is why purges are batched (see scheduler.py).

`raw_scan` looks at the underlying storage including tombstoned rows, which is how
we detect "ghost vectors".
"""
import os

import numpy as np


def make_vectorstore(dim=256, local=False):
    """pgvector (HNSW) when PGVECTOR_DSN is set, otherwise the in-memory stand-in."""
    dsn = None if local else os.getenv("PGVECTOR_DSN")
    if dsn:
        from .pgvectorstore import PgVectorStore
        return PgVectorStore(dsn, dim, purge_mode=os.getenv("PGVECTOR_PURGE", "full"))
    return VectorStore(dim)


class VectorStore:
    kind = "memory"

    def __init__(self, dim=256):
        self.dim = dim
        self._raw = np.zeros((64, dim), dtype=np.float32)   # capacity buffer
        self._n = 0                                         # rows in use
        self._ids = []                                      # row -> vector id
        self._row = {}                                      # vector id -> row
        self._tomb = set()
        self._next = 1
        self.rebuilds = 0

    def add(self, vec):
        if self._n == len(self._raw):                       # amortised growth
            grown = np.zeros((2 * len(self._raw), self.dim), dtype=np.float32)
            grown[:self._n] = self._raw[:self._n]
            self._raw = grown
        vid = self._next
        self._next += 1
        self._raw[self._n] = vec.astype(np.float32)
        self._ids.append(vid)
        self._row[vid] = self._n
        self._n += 1
        return vid

    def get(self, vid):
        return self._raw[self._row[vid]].copy()

    def search(self, q, k=5):
        """Top-k live hits as (id, cosine). Tombstoned rows are still scored and then
        skipped, so tombstones cost query time until the next purge."""
        if not self._n:
            return []
        sims = self._raw[:self._n] @ q
        order = np.argsort(-sims)
        hits = []
        for r in order:
            if self._ids[r] in self._tomb:
                continue
            hits.append((self._ids[r], float(sims[r])))
            if len(hits) == k:
                break
        return hits

    def soft_delete(self, ids):
        self._tomb.update(i for i in ids if i in self._row)

    def purge(self, ids):
        """Physical removal of `ids` (and of every tombstoned row named in `ids`):
        overwrite the bytes, then rebuild the index without those rows. Idempotent."""
        ids = {i for i in ids if i in self._row}
        if not ids:
            return 0
        rows = [self._row[i] for i in ids]
        self._raw[rows] = 0.0                               # overwrite the bytes
        keep = [r for r in range(self._n) if self._ids[r] not in ids]
        fresh = np.zeros((max(64, len(keep) * 2), self.dim), dtype=np.float32)
        fresh[:len(keep)] = self._raw[keep]                 # rebuild without the rows
        self._raw = fresh
        self._ids = [self._ids[r] for r in keep]
        self._row = {vid: r for r, vid in enumerate(self._ids)}
        self._n = len(keep)
        self._tomb -= ids
        self.rebuilds += 1
        return len(ids)

    hard_delete = purge                                     # name used by older code

    def contains_live(self, vid):
        return vid in self._row and vid not in self._tomb

    def contains_raw(self, vid):
        """Are the vector's bytes still physically stored (live or tombstoned)?"""
        return vid in self._row

    def contains_raw_many(self, vids):
        return {int(v): int(v) in self._row for v in vids}

    def raw_scan_many(self, qs, thr=0.99):
        return {k: self.raw_scan(q, thr) for k, q in qs.items()}

    def raw_scan(self, q, thr=0.99):
        """Ids whose stored bytes (live OR tombstoned) are ~identical to q."""
        if not self._n or q is None:
            return []
        sims = self._raw[:self._n] @ q
        return [self._ids[r] for r in np.where(sims >= thr)[0]]

    def dump(self, limit=300):
        """Everything physically stored, including soft-deleted 'ghost' vectors."""
        return [{"vector_id": i,
                 "status": "tombstoned (bytes still stored)" if i in self._tomb else "live",
                 "first_4_values": [round(float(x), 3) for x in self._raw[r][:4]]}
                for r, i in enumerate(self._ids[:limit])]

    def stats(self):
        return {"stored": self._n, "tombstoned": len(self._tomb)}
