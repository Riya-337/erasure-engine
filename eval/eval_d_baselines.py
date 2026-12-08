"""Evaluation D: residual leakage against stronger baselines.

Naive DELETE and soft delete are weak opponents, so two stronger ones are added that already
follow the lineage graph and delete every copy through each store's API, but stop short of
the physical purge:

  naive DELETE               relational DELETE only
  soft delete                DELETE + source documents + vector tombstone (no lineage)
  lineage, logical only      every copy deleted through the APIs, no purge / VACUUM
  lineage + lazy VACUUM      ... plus plain VACUUM (tables and pgvector)
  lineage + VACUUM FULL      the proposed engine (VACUUM FULL on PostgreSQL, VACUUM on SQLite)

Each (patient, strategy) pair starts from a fresh copy of the same data. For every item of
the patient we record the identifier, retrieval and raw-storage probes, and for the patient
whether the name is still in the raw database pages.

Run:  python eval/eval_d_baselines.py [--quick]
"""
import statistics
import sys
import time

from common import save, table

from erasure.baselines import naive_delete, soft_delete
from erasure.engine import ErasureEngine
from erasure.lineage import closure_for_subject
from erasure.physical import scan
from erasure.verifier import Verifier
from erasure.embedder import MODEL
from erasure.world import make_world

QUICK = "--quick" in sys.argv
N_SUBJECTS = 8 if QUICK else 30
STRATEGIES = ["naive DELETE", "soft delete", "lineage, logical only",
              "lineage + lazy VACUUM", "lineage + VACUUM FULL"]


MT = "--mtsamples" in sys.argv
_MT_ROWS = []


def one(idx, strategy, seed=7):
    if MT:
        if not _MT_ROWS:
            from erasure.datasets import load_mtsamples
            _MT_ROWS.extend(load_mtsamples())
        w = make_world(n_patients=40, seed=seed, dataset=_MT_ROWS)
    else:
        w = make_world(seed=seed)
    sid = w.subjects[idx]
    rel = w.rel
    name = rel.query("SELECT name FROM data_subject WHERE subject_id = ?", (sid,))[0]["name"]
    items = closure_for_subject(rel, sid)
    ver = Verifier(rel, w.docs, w.vecs)
    prints = {it["item_id"]: ver.capture(it) for it in items}
    mode = {"lineage + lazy VACUUM": "lazy"}.get(strategy, "full")
    if hasattr(w.vecs, "purge_mode"):
        w.vecs.purge_mode = mode
    eng = ErasureEngine(rel, w.docs, w.vecs, sanitize_mode=mode)

    postponed = 0
    t0 = time.perf_counter()
    if strategy == "naive DELETE":
        naive_delete(rel, w.docs, w.vecs, sid)
    elif strategy == "soft delete":
        soft_delete(rel, w.docs, w.vecs, sid)
    else:
        rid = eng.submit(sid)
        eng.execute_logical(rid)
        if strategy != "lineage, logical only":
            # as in production: if an open transaction holds back the horizon (e.g. an
            # autovacuum ANALYZE), the guard postpones the purge; retry until it runs
            for _ in range(60):
                res = eng.purge([rid])
                if not (res and res.get("blocked")):
                    break
                postponed += 1
                time.sleep(2)
    ms = (time.perf_counter() - t0) * 1000
    # every strategy scrubs the name in data_subject (fair: the residue measured is what
    # the storage keeps, not a name the baseline never tried to remove)
    rel.execute("UPDATE data_subject SET name = '[erased]' WHERE subject_id = ?", (sid,))
    rel.commit()

    by_type = {"id_lookup": 0, "retrieval": 0, "raw_scan": 0}
    leaked = 0
    for it in items:
        res = ver.probe(it, prints[it["item_id"]], name)
        for t, r in res:
            by_type[t] += bool(r)
        leaked += any(r for _, r in res)
    in_pages = bool(scan(rel, [name])[name])
    rel.commit()
    return {"subject": idx, "strategy": strategy, "items": len(items), "leaked": leaked,
            "id": by_type["id_lookup"], "retr": by_type["retrieval"],
            "raw": by_type["raw_scan"], "name_in_pages": in_pages, "ms": ms,
            "postponed": postponed}


def main():
    per = [one(i, s) for s in STRATEGIES for i in range(N_SUBJECTS)]
    rows = []
    for s in STRATEGIES:
        rs = [r for r in per if r["strategy"] == s]
        rl = [100.0 * r["leaked"] / r["items"] for r in rs]
        n_items = sum(r["items"] for r in rs)
        rows.append({
            "strategy": s, "subjects": len(rs), "items": n_items,
            "RL_mean_%": statistics.mean(rl), "RL_sd_%": statistics.pstdev(rl),
            "RL_min_%": min(rl), "RL_max_%": max(rl),
            "id_probe_%": 100.0 * sum(r["id"] for r in rs) / n_items,
            "retrieval_probe_%": 100.0 * sum(r["retr"] for r in rs) / n_items,
            "raw_scan_%": 100.0 * sum(r["raw"] for r in rs) / n_items,
            "name_in_pages_%": 100.0 * sum(r["name_in_pages"] for r in rs) / len(rs),
            "ms_mean": statistics.mean(r["ms"] for r in rs),
            "purges_postponed": sum(r["postponed"] for r in rs),
            "ms_sd": statistics.pstdev(r["ms"] for r in rs)})
    table(rows)
    tag = ("_minilm" if MODEL == "minilm" else "") + ("_mtsamples" if MT else "")
    print("\nsaved", save("d_baselines" + tag, rows), save("d_baselines_per_subject" + tag, per))
    by = {r["strategy"]: r for r in rows}
    assert by["lineage + VACUUM FULL"]["RL_mean_%"] == 0
    assert by["lineage + VACUUM FULL"]["name_in_pages_%"] == 0
    if not MT:   # real notes do not contain the made-up names, so naive DELETE can score below 100%
        assert by["naive DELETE"]["RL_mean_%"] == 100


if __name__ == "__main__":
    main()
