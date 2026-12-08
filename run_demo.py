"""Demo for the DBMS review: compares naive DELETE, soft delete and the lineage-driven
hard-delete engine on the same synthetic hospital data, then walks through one erasure
request end to end and shows the tamper-evident audit proof.

Run:  python3 run_demo.py
Real databases:  PG_DSN="postgresql://user:pw@localhost/erasure" MONGO_URI="mongodb://localhost:27017" python3 run_demo.py
"""
import sys
import time

from erasure.baselines import naive_delete, soft_delete
from erasure.engine import ErasureEngine
from erasure.lineage import closure_for_subject
from erasure.proof import verify_chain
from erasure.datasets import load_mtsamples
from erasure.world import make_world

TARGET = 3  # index of the patient who asks to be forgotten

# `python run_demo.py --mtsamples` uses the Kaggle MTSamples notes in data/mtsamples.csv
DATASET = load_mtsamples() if "--mtsamples" in sys.argv else None


def new_world():
    return make_world(n_patients=40, dataset=DATASET) if DATASET is not None else make_world()


def hr(title=""):
    print("\n" + "=" * 78)
    if title:
        print(title)
        print("=" * 78)


def subject_name(rel, sid):
    return rel.query("SELECT name FROM data_subject WHERE subject_id = ?", (sid,))[0]["name"]


def run_strategy(strategy):
    w = new_world()
    sid = w.subjects[TARGET]
    name = subject_name(w.rel, sid)
    eng = ErasureEngine(w.rel, w.docs, w.vecs)
    items = closure_for_subject(w.rel, sid)
    prints = {it["item_id"]: eng.verifier.capture(it) for it in items}

    t0 = time.perf_counter()
    if strategy == "naive DELETE":
        naive_delete(w.rel, w.docs, w.vecs, sid)
    elif strategy == "soft delete":
        soft_delete(w.rel, w.docs, w.vecs, sid)
    else:
        eng.execute(eng.submit(sid))
    ms = (time.perf_counter() - t0) * 1000
    return eng.verifier.leakage(items, prints, name), ms, len(items)


def main():
    w0 = new_world()
    hr("ERASURE ENGINE DEMO")
    print(f"Relational store : {w0.rel.kind}   (PostgreSQL if PG_DSN is set)")
    print(f"Document store   : {w0.docs.kind}   (MongoDB if MONGO_URI is set)")
    print(f"Vector store     : {w0.vecs.kind}   (pgvector HNSW if PGVECTOR_DSN is set, "
          f"else exact-cosine stand-in)")
    print(f"Data             : {len(w0.subjects)} patients, {w0.docs.count()} documents, "
          f"{w0.vecs.stats()['stored']} vectors")

    # ---- 1. what does one person's data look like? ---------------------------------
    sid = w0.subjects[TARGET]
    name = subject_name(w0.rel, sid)
    items = closure_for_subject(w0.rel, sid)
    hr(f"1. Lineage of one data subject: '{name}'")
    counts = {}
    for it in items:
        key = (it["store_type"], it["kind"])
        counts[key] = counts.get(key, 0) + 1
    for (st, kind), n in sorted(counts.items()):
        print(f"   {st:9s} {kind:8s} x{n}")
    print(f"   -> {len(items)} items to erase, but only "
          f"{sum(1 for i in items if i['kind'] == 'source' and i['store_type'] == 'postgres')} "
          f"is a relational row (the only thing a plain DELETE sees)")

    # ---- 2. strategy comparison -----------------------------------------------------
    hr("2. Residual leakage after erasure (same data, same subject)")
    print(f"   {'strategy':16s} {'leaked/total':>13s} {'leak %':>7s}   "
          f"{'postgres':>9s} {'mongo':>7s} {'vector':>7s}   {'time':>9s}")
    results = {}
    for strat in ["naive DELETE", "soft delete", "lineage + hard delete"]:
        leak, ms, total = run_strategy(strat)
        results[strat] = leak
        bs = leak["by_store"]
        cell = lambda s: f"{bs[s][0]}/{bs[s][1]}" if s in bs else "-"
        print(f"   {strat:16s} {leak['leaked']:>5d}/{total:<7d} "
              f"{100 * leak['leaked'] / total:>6.0f}%   "
              f"{cell('postgres'):>9s} {cell('mongo'):>7s} {cell('vector'):>7s}   {ms:>7.1f}ms")

    # ---- 3. one request end to end --------------------------------------------------
    hr("3. One erasure request end to end (lineage + hard delete)")
    w = new_world()
    eng = ErasureEngine(w.rel, w.docs, w.vecs)
    rel = w.rel
    others_before = len(w.subjects) - 1
    out = []
    notes0, vecs0 = w.docs.count("clinical_notes"), w.vecs.stats()["stored"]
    gone = {"clinical_notes": 0, "vec": 0}    # what must disappear, counted before erasing
    for idx in (TARGET, TARGET + 1):          # two requests, so the proof chain has 2 links
        s = w.subjects[idx]
        for it in closure_for_subject(rel, s):
            a = it["store_ref"].split(":")[0]
            if a in gone:
                gone[a] += 1
        rid = eng.submit(s)
        out.append((s, rid, eng.execute(rid)))

    s, rid, res = out[0]
    tasks = rel.query("SELECT t.task_id, t.status, t.time_ms, d.kind, st.store_type "
                      "FROM deletion_task t JOIN data_item d ON d.item_id = t.item_id "
                      "JOIN store st ON st.store_id = d.store_id "
                      "WHERE t.request_id = ? ORDER BY t.task_id", (rid,))
    print(f"   request #{rid}: {res['items']} deletion tasks, all "
          f"{'done' if res['failed_tasks'] == 0 else 'NOT done'}")
    for t in tasks[:6]:
        print(f"     task {t['task_id']:>3}  {t['store_type']:9s} {t['kind']:8s} "
              f"{t['status']}  {float(t['time_ms']):.3f} ms")
    if len(tasks) > 6:
        print(f"     ... {len(tasks) - 6} more")
    probes = rel.query("SELECT p.probe_type, p.residual_found FROM verification_probe p "
                       "JOIN deletion_task t ON t.task_id = p.task_id WHERE t.request_id = ?",
                       (rid,))
    by_type = {}
    for p in probes:
        by_type.setdefault(p["probe_type"], [0, 0])
        by_type[p["probe_type"]][1] += 1
        by_type[p["probe_type"]][0] += bool(p["residual_found"])
    for k, (bad, n) in by_type.items():
        print(f"     probe {k:9s}: {n} run, {bad} residual traces")
    print(f"   residual traces : {res['residuals']}")
    print(f"   finished in time: {res['on_time']}  ({res['seconds'] * 1000:.1f} ms total)")
    print(f"   audit proof     : {res['proof']}")
    print(f"   name in DB now  : '{subject_name(rel, s)}'")

    # collateral damage check: everyone else must be untouched
    erased = len(out)
    pg_left = rel.query("SELECT COUNT(*) AS n FROM patient_record")[0]["n"]
    notes_left = w.docs.count("clinical_notes")
    vecs_left = w.vecs.stats()["stored"]
    ok_collateral = (pg_left == len(w.subjects) - erased and
                     notes_left == notes0 - gone["clinical_notes"] and
                     vecs_left == vecs0 - gone["vec"])
    print(f"   other patients intact (rows/notes/vectors): {ok_collateral}")

    # ---- 4. tamper evidence ----------------------------------------------------------
    hr("4. Tamper-evident audit chain")
    print("   chain before tampering:", verify_chain(rel))
    victim = rel.query("SELECT probe_id FROM verification_probe ORDER BY probe_id LIMIT 1")[0]
    rel.execute("UPDATE verification_probe SET residual_found = ? WHERE probe_id = ?",
                (True, victim["probe_id"]))
    print(f"   (someone edits probe #{victim['probe_id']} after the fact ...)")
    print("   chain after tampering :", verify_chain(rel))

    # ---- self-check ------------------------------------------------------------------
    assert results["lineage + hard delete"]["leaked"] == 0
    assert results["naive DELETE"]["leaked"] > results["soft delete"]["leaked"] > 0
    assert res["residuals"] == 0 and res["proof"] and ok_collateral
    print("\nSelf-check passed.")


if __name__ == "__main__":
    main()
