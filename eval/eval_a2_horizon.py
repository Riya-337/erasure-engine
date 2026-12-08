"""Evaluation A2 (PostgreSQL only): an open transaction anywhere defeats VACUUM FULL.

PostgreSQL keeps every dead tuple that some open transaction might still see. So if any
session (a report, an idle-in-transaction connection, a stuck migration) holds a
transaction while the purge runs, VACUUM FULL copies the "erased" rows and vectors into
the rebuilt table and index. The erasure looks done, and the bytes are still there.

Scenarios, each over several subjects:
  no open transaction            purge -> certified
  open transaction, no guard     purge anyway (force) -> residue; physical probe refuses
  open transaction, horizon guard purge postponed (request stays 'logical'); after the
                                 other session ends, purge -> certified

Run:  PG_DSN=... [PGVECTOR_DSN=...] python eval/eval_a2_horizon.py
"""
import os

import psycopg2

from common import save, table

from erasure.engine import ErasureEngine
from erasure.lineage import closure_for_subject
from erasure.physical import scan
from erasure.world import make_world

SUBJECTS = [0, 3, 7, 12, 19]


def one(idx, scenario):
    w = make_world()
    sid = w.subjects[idx]
    name = w.rel.query("SELECT name FROM data_subject WHERE subject_id = ?", (sid,))[0]["name"]
    vids = [int(i["store_ref"].split(":")[1]) for i in closure_for_subject(w.rel, sid)
            if i["store_type"] == "vector"]
    fps = {v: w.vecs.get(v) for v in vids}
    other = psycopg2.connect(os.environ["PG_DSN"])
    if scenario != "no open transaction":
        other.cursor().execute("SELECT txid_current()")      # holds an xid, then idles
    e = ErasureEngine(w.rel, w.docs, w.vecs)
    rid = e.submit(sid)
    e.execute_logical(rid)
    res = e.purge([rid], force=(scenario == "open transaction, no guard"))
    postponed = bool(res and res.get("blocked"))
    blocker = res["blocked"][0]["backend_type"] if postponed else ""
    if postponed:                                             # the other session finishes
        other.commit()
        res = e.purge([rid])
    other.close()
    s = e._summary(rid)
    return {"subject_index": idx, "scenario": scenario, "postponed": postponed,
            "blocked_by": blocker,
            "status": s["status"], "certified": bool(s["proof"]),
            "name_in_pages": bool(scan(w.rel, [name])[name]),
            "ghost_vectors": sum(w.vecs.contains_raw(v) or bool(w.vecs.raw_scan(fps[v]))
                                 for v in vids)}


def main():
    assert os.getenv("PG_DSN"), "PostgreSQL only: set PG_DSN"
    rows = [one(i, sc) for sc in ("no open transaction", "open transaction, no guard",
                                  "open transaction, horizon guard") for i in SUBJECTS]
    table(rows)
    print("\nsaved", save("a2_horizon", rows))
    for r in rows:
        if r["scenario"] == "open transaction, no guard":
            assert not r["certified"] and r["name_in_pages"]
        else:
            assert r["certified"] and not r["name_in_pages"] and r["ghost_vectors"] == 0


if __name__ == "__main__":
    main()
