"""Evaluation A: physical residue below the query layer.

For several store sizes, erase a sample of subjects with each strategy and then read the
raw storage: is the subject's name still in the relational pages, and are the subject's
vectors still physically stored? Also reports what the physical purge costs.

Strategies
  naive DELETE             baseline: relational DELETE only
  soft delete              baseline: DELETE + doc delete + vector tombstone
  lineage, no sanitize     our engine, logical erasure + vector purge, no VACUUM
  lineage + secure_delete  SQLite PRAGMA secure_delete (zero on free), no VACUUM
  lineage + VACUUM         our engine as designed (full sanitization)

Finding: page splits during ordinary INSERTs leave stale copies of rows in the free space
of B-tree pages ("stale_copies_before_%", measured before anything is erased).
secure_delete only zeroes bytes freed by the DELETE itself, so those copies survive it;
only a full rewrite (VACUUM) removes them.

Run:  python eval/eval_a_physical.py [--quick]
"""
import os
import random
import sys
import time

from common import save, table

from erasure.baselines import naive_delete, soft_delete
from erasure.engine import ErasureEngine
from erasure.lineage import closure_for_subject
from erasure.physical import scan, secure_delete
from erasure.world import make_world

QUICK = "--quick" in sys.argv
SIZES = [100, 500] if QUICK else [100, 500, 2000]
SAMPLE = 10 if QUICK else 25
PG = bool(os.getenv("PG_DSN"))
# secure_delete is SQLite-only; on PostgreSQL compare plain (lazy) VACUUM instead.
# "lineage + VACUUM" is VACUUM on SQLite and VACUUM FULL on PostgreSQL.
STRATEGIES = ["naive DELETE", "soft delete", "lineage, no sanitize",
              "lineage + lazy VACUUM" if PG else "lineage + secure_delete", "lineage + VACUUM"]


def db_bytes(rel):
    if rel.kind == "postgres":
        return rel.query("SELECT pg_database_size(current_database()) AS n")[0]["n"]
    return len(rel.raw_bytes())


def stale_copies(rel, names):
    """Subjects with more physical copies of their name than live rows (2) BEFORE any erasure."""
    if rel.kind == "postgres":
        hits = scan(rel, names)
        return sum(len(hits[n]) > 2 for n in names)
    img = rel.raw_bytes()
    return sum(img.count(n.encode()) > 2 for n in names)


def run(n, strategy, seed=11):
    w = make_world(n_patients=n, seed=seed)
    rel = w.rel
    targets = random.Random(seed).sample(w.subjects, min(SAMPLE, len(w.subjects)))
    names = {s: rel.query("SELECT name FROM data_subject WHERE subject_id = ?", (s,))[0]["name"]
             for s in targets}
    vec_ids = {s: [int(it["store_ref"].split(":")[1]) for it in closure_for_subject(rel, s)
                   if it["store_type"] == "vector"] for s in targets}
    vec_fp = {v: w.vecs.get(v) for s in targets for v in vec_ids[s]}   # kept in memory only
    stale = stale_copies(rel, list(names.values()))
    mode = {"lineage, no sanitize": "none", "lineage + secure_delete": "none",
            "lineage + lazy VACUUM": "lazy"}.get(strategy, "full")
    eng = ErasureEngine(rel, w.docs, w.vecs, sanitize_mode=mode)
    if hasattr(w.vecs, "purge_mode"):                 # pgvector: same VACUUM level as the tables
        w.vecs.purge_mode = "lazy" if mode == "lazy" else "full"
    if strategy == "lineage + secure_delete":
        secure_delete(rel, True)
    batch_ms, t0 = [], time.perf_counter()
    for s in targets:
        if strategy == "naive DELETE":
            naive_delete(rel, w.docs, w.vecs, s)
        elif strategy == "soft delete":
            soft_delete(rel, w.docs, w.vecs, s)
        else:
            rid = eng.submit(s)
            eng.execute_logical(rid)
            res = eng.purge([rid])
            batch_ms.append(res["seconds"] * 1000)
    total_ms = (time.perf_counter() - t0) * 1000
    if strategy in ("naive DELETE", "soft delete"):   # baselines do not scrub the name
        for s in targets:
            rel.execute("UPDATE data_subject SET name = '[erased]' WHERE subject_id = ?", (s,))
        rel.commit()
    hits = scan(rel, list(names.values()))
    name_left = sum(bool(hits[names[s]]) for s in targets)
    # ghost vector = its bytes are still physically stored (dead tuple, HNSW element, tombstone)
    ghosts = sum(any(w.vecs.contains_raw(v) or bool(w.vecs.raw_scan(vec_fp[v]))
                     for v in vec_ids[s]) for s in targets)
    return {"subjects": n, "strategy": strategy, "erased": len(targets),
            "stale_copies_before_%": 100.0 * stale / len(targets),
            "name_in_pages_%": 100.0 * name_left / len(targets),
            "ghost_vectors_%": 100.0 * ghosts / len(targets),
            "db_bytes": db_bytes(rel),
            "ms_per_request": total_ms / len(targets),
            "purge_ms_per_request": sum(batch_ms) / len(batch_ms) if batch_ms else 0.0}


def main():
    rows = [run(n, s) for n in SIZES for s in STRATEGIES]
    table(rows)
    print("\nsaved", save("a_physical", rows))
    by = {(r["subjects"], r["strategy"]): r for r in rows}
    for n in SIZES:   # the claims the paper makes, checked on every run
        assert by[(n, "lineage + VACUUM")]["name_in_pages_%"] == 0
        assert by[(n, "lineage + VACUUM")]["ghost_vectors_%"] == 0
        if not PG:   # on PostgreSQL, page pruning during later reads removes residue by chance
            assert by[(n, "lineage, no sanitize")]["name_in_pages_%"] > 0
        assert by[(n, "soft delete")]["ghost_vectors_%"] > 0


if __name__ == "__main__":
    main()
