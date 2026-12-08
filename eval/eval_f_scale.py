"""Evaluation F (real stack only): does the engine still work, and what does it cost, at
1,000 / 10,000 / 100,000 patients?

For each store size (built with the bulk loader):
  1. lineage query time per subject (recursive CTE over the whole graph)
  2. one request erased on its own: logical phase + its own purge  -> single-purge cost
  3. 20 more requests: logical phase only, then
       residue measured before any purge (name in raw pages, ghost vectors),
       then ONE batched purge for all 20  -> batch cost, residue after, certificates
  4. batching saving = 20 x single purge / batch purge

Run:  EMBEDDER=minilm PG_DSN=... MONGO_URI=... PGVECTOR_DSN=... python eval/eval_f_scale.py [--quick]
"""
import os
import random
import statistics as st
import sys
import time

from common import save, table

from erasure.embedder import MODEL
from erasure.engine import ErasureEngine
from erasure.lineage import closure_for_subject
from erasure.physical import scan
from erasure.verifier import VEC_THRESHOLD
from erasure.world_bulk import make_world_bulk

QUICK = "--quick" in sys.argv
SIZES = [1000, 10000] if QUICK else [1000, 10000, 100000]
if "--sizes" in sys.argv:                      # e.g. --sizes 100000 (earlier sizes kept from a previous run)
    SIZES = [int(x) for x in sys.argv[sys.argv.index("--sizes") + 1].split(",")]
BATCH = 20
BATCH_100K = 10      # fewer requests at 100,000 patients: each logical phase takes about a minute there


def residue(w, names, vids, fps):
    hits = scan(w.rel, list(names.values()))
    name_left = sum(bool(hits[n]) for n in names.values())
    by_id = w.vecs.contains_raw_many([v for vs in vids.values() for v in vs])
    by_bytes = w.vecs.raw_scan_many({v: fps[v] for vs in vids.values() for v in vs}, VEC_THRESHOLD)
    ghosts = sum(any(by_id[v] or by_bytes[v] for v in vs) for vs in vids.values())
    w.rel.commit()
    return 100.0 * name_left / len(names), 100.0 * ghosts / len(names)


def run(n):
    print(f"\n=== {n} patients", flush=True)
    w = make_world_bulk(n, seed=7)
    rel = w.rel
    batch_n = BATCH if n < 100000 else BATCH_100K
    targets = random.Random(n).sample(w.subjects, batch_n + 1)
    single, batch = targets[0], targets[1:]

    t = time.perf_counter()
    closures = {s: closure_for_subject(rel, s) for s in targets}
    q_ms = (time.perf_counter() - t) * 1000 / len(targets)
    rel.commit()
    names = {s: rel.query("SELECT name FROM data_subject WHERE subject_id = ?", (s,))[0]["name"] for s in batch}
    vids = {s: [int(i["store_ref"].split(":")[1]) for i in closures[s] if i["store_type"] == "vector"] for s in batch}
    fps = {v: w.vecs.get(v) for vs in vids.values() for v in vs}
    eng = ErasureEngine(rel, w.docs, w.vecs)

    rid = eng.submit(single)
    eng.execute_logical(rid)
    t = time.perf_counter()
    r1 = eng.purge([rid])
    single_s = time.perf_counter() - t
    print(f"  single request purged in {single_s:.1f} s, certified={bool(r1 and not r1.get('blocked'))}", flush=True)

    t = time.perf_counter()
    rids = []
    for s in batch:
        rid = eng.submit(s)
        eng.execute_logical(rid)
        rids.append(rid)
    logical_ms = (time.perf_counter() - t) * 1000 / len(batch)
    name_before, ghost_before = residue(w, names, vids, fps)
    print(f"  logical phase {logical_ms:.0f} ms/request; before purge: name {name_before:.0f}%, ghosts {ghost_before:.0f}%", flush=True)

    t = time.perf_counter()
    eng.purge(rids)
    batch_s = time.perf_counter() - t
    name_after, ghost_after = residue(w, names, vids, fps)
    certified = rel.query("SELECT COUNT(*) AS n FROM erasure_request WHERE status = 'completed'")[0]["n"]
    db_mb = rel.query("SELECT pg_database_size(current_database()) AS n")[0]["n"] / 2**20
    mongo_mb = w.docs.db.command("dbStats")["dataSize"] / 2**20
    rel.commit()
    print(f"  batch of {batch_n} purged in {batch_s:.1f} s; after: name {name_after:.0f}%, ghosts {ghost_after:.0f}%, "
          f"certified {certified}/{batch_n + 1}", flush=True)
    return {"patients": n, "items": w.stats["items"], "lineage_edges": w.stats["edges"],
            "documents": w.stats["documents"], "vectors": w.stats["vectors"], "embedder": MODEL,
            "load_s": w.stats["load_s"], "pg_MB": db_mb, "mongo_MB": mongo_mb,
            "lineage_query_ms": q_ms, "items_per_subject": st.mean(len(c) for c in closures.values()),
            "logical_ms_per_request": logical_ms,
            "name_in_pages_before_purge_%": name_before, "ghost_vectors_before_purge_%": ghost_before,
            "single_purge_s": single_s, "batch_purge_s": batch_s, "batch_size": batch_n,
            "batching_saving_x": batch_n * single_s / batch_s,
            "name_in_pages_after_%": name_after, "ghost_vectors_after_%": ghost_after,
            "certified": certified, "requests": batch_n + 1}


def main():
    assert os.getenv("PG_DSN") and os.getenv("MONGO_URI") and os.getenv("PGVECTOR_DSN"), "real stack only"
    rows = [run(n) for n in SIZES]
    print()
    table(rows, ["patients", "items", "vectors", "load_s", "pg_MB", "lineage_query_ms", "logical_ms_per_request",
                 "name_in_pages_before_purge_%", "ghost_vectors_before_purge_%", "single_purge_s", "batch_purge_s",
                 "batching_saving_x", "name_in_pages_after_%", "ghost_vectors_after_%", "certified"])
    print("\nsaved", save("f_scale_" + MODEL, rows))
    for r in rows:
        assert r["name_in_pages_after_%"] == 0 and r["ghost_vectors_after_%"] == 0
        assert r["certified"] == r["requests"]


if __name__ == "__main__":
    main()
