"""Part 3: the verifier. Probes every store after deletion.

Three probe types (matching VERIFICATION_PROBE.probe_type):
  id_lookup  - does the item still exist under its identifier?
  retrieval  - can the content still be *found* by searching (text search in the
               document store, nearest-neighbour search in the vector index)?
  raw_scan   - do the underlying bytes still exist, e.g. a soft-deleted ghost vector?

An identifier-only audit would stop at id_lookup, which is exactly the gap that
soft-delete systems fall into.
"""
from .embedder import MODEL

# Cosine at which a stored vector counts as a copy of the erased one. A copy kept by the
# store (dead tuple, HNSW element, re-normalised) has cosine ~1.0. With the hashed embedder
# different patients never come close, so 0.99 is used; with the neural model, notes of
# patients whose names differ by one initial reach 0.9968 (measured), so 0.9999 is needed
# to avoid mistaking another patient's live vector for a leftover copy.
VEC_THRESHOLD = 0.9999 if MODEL == "minilm" else 0.99


class Verifier:
    def __init__(self, rel, docs, vecs):
        self.rel, self.docs, self.vecs = rel, docs, vecs

    @staticmethod
    def _ref(store_ref):
        a, b = store_ref.split(":", 1)
        return a, b

    def capture(self, item):
        """Fingerprint taken BEFORE deletion and kept only in memory (never persisted):
        the document text or the vector, so we can search for it afterwards."""
        a, b = self._ref(item["store_ref"])
        if item["store_type"] == "mongo":
            doc = self.docs.get(a, b)
            return doc["text"] if doc else None
        if item["store_type"] == "vector":
            return self.vecs.get(int(b))
        return None

    def probe(self, item, fingerprint, subject_name):
        """Returns [(probe_type, residual_found), ...] for one item."""
        a, b = self._ref(item["store_ref"])
        t = item["store_type"]
        if t == "postgres":
            rows = self.rel.query(f"SELECT 1 AS x FROM {a} WHERE record_id = ?", (int(b),))
            # Subject-level sweep for UNTRACKED copies: is the person's name still
            # findable anywhere in the document store? Attached to the subject's
            # relational item so it is recorded once per request.
            return [("id_lookup", bool(rows)),
                    ("retrieval", bool(self.docs.find_text(subject_name)))]
        if t == "mongo":
            # Item-specific: can this exact content still be found by text search?
            return [("id_lookup", self.docs.get(a, b) is not None),
                    ("retrieval", bool(fingerprint) and bool(self.docs.find_text(fingerprint)))]
        if t == "vector":
            vid = int(b)
            hits = self.vecs.search(fingerprint, k=5)
            return [("id_lookup", self.vecs.contains_live(vid)),
                    ("retrieval", any(s >= VEC_THRESHOLD for _, s in hits)),
                    ("raw_scan", bool(self.vecs.raw_scan(fingerprint, VEC_THRESHOLD)))]
        raise ValueError(t)

    def probe_logical(self, item, fingerprint, subject_name):
        """Phase-1 probes: can the data still be reached through any query path?
        (Tombstoned vectors pass here on purpose; their bytes are checked in phase 2.)"""
        return [(t, r) for t, r in self.probe(item, fingerprint, subject_name)
                if t != "raw_scan"]

    def ghost_vectors(self, items, fingerprints):
        """Batch raw-storage probe for vector items: {item_id: bytes still stored?}.
        Each store reads its pages once for the whole batch (raw_scan_many)."""
        vec = [it for it in items if it["store_type"] == "vector"]
        if not vec:
            return {}
        vid = {it["item_id"]: int(self._ref(it["store_ref"])[1]) for it in vec}
        by_id = self.vecs.contains_raw_many(vid.values())
        by_bytes = self.vecs.raw_scan_many({i: fingerprints.get(i) for i in vid}, VEC_THRESHOLD)
        return {i: by_id[vid[i]] or bool(by_bytes[i]) for i in vid}

    def probe_physical(self, item, fingerprint, name_in_pages, ghost=None):
        """Phase-2 probes on raw storage, after the purge.
        name_in_pages: did the page scan (physical.scan) find the subject's name?
        ghost: precomputed result of ghost_vectors() for this item (batch mode)."""
        t = item["store_type"]
        if t == "postgres":
            return [("physical", name_in_pages)]
        if t == "vector":
            if ghost is None:
                ghost = self.ghost_vectors([item], {item["item_id"]: fingerprint})[item["item_id"]]
            return [("raw_scan", ghost)]
        return []   # documents: freed on delete in the stand-in; MongoDB files not scanned

    def leakage(self, items, fingerprints, subject_name):
        """Independent leakage measurement used to compare strategies.
        An item 'leaks' if ANY probe finds a residual trace."""
        by_store = {}
        leaked = 0
        for it in items:
            res = self.probe(it, fingerprints[it["item_id"]], subject_name)
            bad = any(r for _, r in res)
            leaked += bad
            s = by_store.setdefault(it["store_type"], [0, 0])
            s[0] += bad
            s[1] += 1
        return {"leaked": leaked, "total": len(items), "by_store": by_store}
