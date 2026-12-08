"""Visual demo: a small local web app on top of the real erasure engine.

Run:   python app.py        (opens http://127.0.0.1:8765 in your browser)
Needs: Python + numpy only. Uses PG_DSN / MONGO_URI if you set them.

Every button in the page calls the same engine code that run_demo.py uses.
"""
import html
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from erasure.baselines import naive_delete, soft_delete
from erasure.datasets import load_mtsamples, mtsamples_available
from erasure.engine import ErasureEngine
from erasure.lineage import closure_for_subject, to_utc, to_utc_iso
from erasure.proof import GENESIS, verify_chain
from erasure.world import make_world
from erasure.db import DatabaseBusy

UI_FILE = Path(__file__).parent / "ui" / "index.html"
DEFAULT_PATIENT_INDEX = 3
LAST = {}   # the most recent lineage run: tamper test and certificate use it
VIEW = {}   # the database state shown in the viewer (after the most recent run of any method)
STRATEGY_NAME = {"naive": "Naive DELETE", "soft": "Soft delete", "lineage": "Lineage + hard delete"}
CONFIG = {"dataset": "synthetic"}   # which data the demo is built from
_ROWS = {}                          # parsed MTSamples rows, loaded when the dataset is selected


def new_world(preview=False):
    """A fresh copy of the demo data for the selected dataset.

    With PostgreSQL / MongoDB / pgvector all worlds share the same databases, so building
    a new one wipes the data of the previous one and closes its connections. Read-only
    views (patient list, lineage graph) therefore use preview=True: a private in-memory
    copy of the same data, which leaves the last run (certificate, tamper test, database
    viewer) intact."""
    if CONFIG["dataset"] == "mtsamples":
        if "mt" not in _ROWS:
            _ROWS["mt"] = load_mtsamples()
        return make_world(n_patients=40, dataset=_ROWS["mt"], local=preview)
    return make_world(local=preview)


def _end_transactions():
    """Close the transaction left open by the reads of the request just served.

    psycopg2 starts a transaction on the first query and keeps it open until commit or
    rollback. Left open, it holds locks on the tables (another demo or a test run then
    waits on them and fails with "lock timeout") and keeps dead tuples alive, which
    defeats VACUUM. Committing ends it; the engine has already committed its own writes."""
    for w in {id(d["w"]): d["w"] for d in (LAST, VIEW) if d.get("w")}.values():
        if w.rel.kind == "postgres" and _alive(w):
            try:
                w.rel.conn.commit()
            except Exception:
                w.rel.conn.rollback()


def backend_kinds():
    """Which real stores the runs use (from the environment, without building a world)."""
    return {"relational": "postgres" if os.getenv("PG_DSN") else "sqlite",
            "documents": "mongodb" if os.getenv("MONGO_URI") else "memory",
            "vectors": "pgvector" if os.getenv("PGVECTOR_DSN") else "memory"}


def _alive(w):
    """False once a later run on the shared databases has closed this world's connections."""
    for conn in (getattr(w.rel, "conn", None), getattr(w.vecs, "conn", None)):
        if conn is not None and getattr(conn, "closed", False):
            return False
    return True


def dataset_list():
    return [{"id": "synthetic", "name": "Synthetic hospital (generated)", "available": True},
            {"id": "mtsamples", "name": "Kaggle: Medical Transcriptions",
             "available": mtsamples_available()}]


def api_dataset(name):
    if name not in ("synthetic", "mtsamples"):
        raise ValueError("Unknown dataset.")
    if name == "mtsamples":
        if not mtsamples_available():
            raise ValueError("data/mtsamples.csv was not found. Download the dataset from Kaggle "
                             "and save it in the data folder (see data/README.txt).")
        _ROWS["mt"] = load_mtsamples()          # clear error if the file is not in the expected format
    CONFIG["dataset"] = name
    LAST.clear()
    VIEW.clear()
    return {"ok": True, "dataset": name}

LABELS = {"patient_record": "Patient table row", "clinical_notes": "Clinical note",
          "answer_cache": "Cached chatbot answer", "dept_summary": "Department summary",
          "vec": "Embedding"}
REASONS = {("postgres", "id_lookup"): "row still in table",
           ("postgres", "retrieval"): "name found in documents",
           ("mongo", "id_lookup"): "still stored",
           ("mongo", "retrieval"): "still searchable",
           ("vector", "id_lookup"): "still in live index",
           ("vector", "retrieval"): "returned by search",
           ("vector", "raw_scan"): "bytes still on disk"}


def _node(w, row, owner):
    store_type, kind = row["store_type"], row["kind"]
    col, ref = row["store_ref"].split(":", 1)
    label = LABELS["vec" if store_type == "vector" else col]
    if owner == "other":
        sub = "belongs to another patient"
    elif store_type == "mongo":
        doc = w.docs.get(col, ref)
        sub = doc["text"] if doc else ""
    elif store_type == "postgres":
        r = w.rel.query("SELECT full_name, diagnosis FROM patient_record WHERE record_id = ?",
                        (int(ref),))
        sub = f"{r[0]['full_name']} - {r[0]['diagnosis']}" if r else ""
    else:
        sub = f"vector #{ref}"
    layer = "source" if (kind == "source" or owner == "other") else "derived"
    return {"id": row["item_id"], "store": store_type, "kind": kind, "label": label,
            "sub": sub, "owner": owner, "layer": layer, "col": col}


def lineage_view(w, items):
    ids = {it["item_id"] for it in items}
    edges = [e for e in w.rel.query("SELECT parent_item_id AS p, child_item_id AS c FROM lineage_edge")
             if e["c"] in ids]
    nodes = [_node(w, it, "this") for it in items]
    for gid in sorted({e["p"] for e in edges} - ids):
        row = w.rel.query("SELECT d.item_id, d.kind, d.store_ref, s.store_type FROM data_item d "
                          "JOIN store s ON s.store_id = d.store_id WHERE d.item_id = ?", (gid,))[0]
        nodes.append(_node(w, row, "other"))
    return nodes, [{"from": e["p"], "to": e["c"]} for e in edges]


def api_state():
    w = new_world(preview=True)
    subjects = [{"id": s, "name": w.rel.query("SELECT name FROM data_subject WHERE subject_id = ?",
                                              (s,))[0]["name"],
                 "items": len(closure_for_subject(w.rel, s))} for s in w.subjects]
    return {"dataset": CONFIG["dataset"], "datasets": dataset_list(),
            "backend": backend_kinds(),
            "counts": {"patients": len(w.subjects), "documents": w.docs.count(),
                       "vectors": w.vecs.stats()["stored"]},
            "subjects": subjects,
            "default": min(subjects, key=lambda s: (abs(s["items"] - 8), s["id"]))["id"]}


def api_lineage(sid):
    w = new_world(preview=True)
    nodes, edges = lineage_view(w, closure_for_subject(w.rel, sid))
    return {"nodes": nodes, "edges": edges}


def _run(strategy, sid):
    w = new_world()
    eng = ErasureEngine(w.rel, w.docs, w.vecs)
    name = w.rel.query("SELECT name FROM data_subject WHERE subject_id = ?", (sid,))[0]["name"]
    items = closure_for_subject(w.rel, sid)
    nodes, edges = lineage_view(w, items)
    prints = {it["item_id"]: eng.verifier.capture(it) for it in items}

    res = None
    t0 = time.perf_counter()
    if strategy == "naive":
        naive_delete(w.rel, w.docs, w.vecs, sid)
    elif strategy == "soft":
        soft_delete(w.rel, w.docs, w.vecs, sid)
    elif strategy == "lineage":
        res = eng.execute(eng.submit(sid))
    else:
        raise ValueError(f"unknown strategy {strategy}")
    ms = (time.perf_counter() - t0) * 1000

    results, by_store, leaked = {}, {}, 0
    for it in items:
        probes = eng.verifier.probe(it, prints[it["item_id"]], name)
        bad = any(r for _, r in probes)
        results[it["item_id"]] = {"leaked": bad,
                                  "reasons": [REASONS[(it["store_type"], t)] for t, r in probes if r]}
        leaked += bad
        s = by_store.setdefault(it["store_type"], [0, 0])
        s[0] += bad
        s[1] += 1
    summary = {"leaked": leaked, "total": len(items), "by_store": by_store, "ms": ms}
    return w, eng, sid, nodes, edges, items, results, summary, res


def certificate(w, res, sid):
    rel = w.rel
    probes = rel.query("SELECT p.probe_type AS t, p.residual_found AS r FROM verification_probe p "
                       "JOIN deletion_task k ON k.task_id = p.task_id WHERE k.request_id = ?",
                       (res["request_id"],))
    by = {}
    for p in probes:
        b = by.setdefault(p["t"], [0, 0])
        b[0] += 1
        b[1] += bool(p["r"])
    req = rel.query("SELECT requested_at, deadline FROM erasure_request WHERE request_id = ?",
                    (res["request_id"],))[0]
    sub = rel.query("SELECT name, jurisdiction FROM data_subject WHERE subject_id = ?", (sid,))[0]
    issued = rel.query("SELECT issued_at FROM audit_proof WHERE request_id = ?", (res["request_id"],))
    prior = rel.query("SELECT proof_hash FROM audit_proof WHERE request_id <> ? "
                      "ORDER BY proof_id DESC LIMIT 1", (res["request_id"],))
    stores = {}
    for r in rel.query("SELECT st.store_type AS s, d.kind AS k, COUNT(*) AS n FROM deletion_task t "
                       "JOIN data_item d ON d.item_id = t.item_id JOIN store st ON st.store_id = d.store_id "
                       "WHERE t.request_id = ? GROUP BY st.store_type, d.kind", (res["request_id"],)):
        stores.setdefault(r["s"], {"source": 0, "derived": 0})[r["k"]] = r["n"]
    return {"request_id": res["request_id"], "subject_id": sid, "jurisdiction": sub["jurisdiction"],
            "tasks": res["items"], "residuals": res["residuals"],
            "failed_tasks": res["failed_tasks"], "on_time": res["on_time"],
            "seconds_ms": res["seconds"] * 1000, "proof": res["proof"],
            "probes": by, "name_after": sub["name"], "stores": stores,
            "issued_at": to_utc_iso(issued[0]["issued_at"]) if issued else None,
            "prev_hash": prior[0]["proof_hash"] if prior else GENESIS,
            "requested_at": to_utc_iso(req["requested_at"]), "deadline": to_utc_iso(req["deadline"])}


def api_v2_baseline(mode, sid):
    """Version 2: lineage-complete deletion WITHOUT the disk cleanup, or with plain VACUUM only,
    then look into the raw database pages for what is left."""
    from erasure.physical import scan
    from erasure.verifier import Verifier
    w = new_world()
    name = w.rel.query("SELECT name FROM data_subject WHERE subject_id = ?", (sid,))[0]["name"]
    items = closure_for_subject(w.rel, sid)
    ver = Verifier(w.rel, w.docs, w.vecs)
    prints = {it["item_id"]: ver.capture(it) for it in items}
    lazy = mode == "lazy"
    if hasattr(w.vecs, "purge_mode"):
        w.vecs.purge_mode = "lazy" if lazy else "full"
    eng = ErasureEngine(w.rel, w.docs, w.vecs, sanitize_mode="lazy" if lazy else "full")
    t0 = time.perf_counter()
    rid = eng.submit(sid)
    eng.execute_logical(rid)
    if mode != "logical":
        eng.purge([rid], force=True)
    ms = (time.perf_counter() - t0) * 1000
    w.rel.execute("UPDATE data_subject SET name = '[erased]' WHERE subject_id = ?", (sid,))
    w.rel.commit()
    leaked, by_q, by_disk = 0, 0, 0
    for it in items:
        res = dict(ver.probe(it, prints[it["item_id"]], name))
        q = bool(res.get("id_lookup") or res.get("retrieval"))
        d = bool(res.get("raw_scan"))
        by_q += q; by_disk += d; leaked += q or d
    pages = scan(w.rel, [name])[name]
    dump = _page_dump(w.rel, pages, name)
    w.rel.commit()
    return {"mode": mode, "dump": dump, "name": name, "items": len(items), "leaked": leaked, "found_by_query": by_q,
            "found_on_disk": by_disk, "name_pages": sorted({(f"{h[0]} page {h[1]}" if isinstance(h, (tuple, list)) and len(h) > 1 else str(h)) for h in pages})[:6],
            "name_in_pages": bool(pages), "ms": ms}


def _page_dump(rel, locations, name):
    """Raw bytes around the first place the (deleted) name still sits in a database page."""
    if not locations:
        return None
    loc = locations[0]
    try:
        if rel.kind == "postgres":
            relname, block = loc.split(":")
            data = bytes(rel.query("SELECT get_raw_page(?, ?) AS p", (relname, int(block)))[0]["p"])
            where = f"PostgreSQL table {relname}, 8 KB page {block}"
        else:
            img = rel.raw_bytes()
            psize = rel.query("PRAGMA page_size")[0]["page_size"]
            pg = int(loc.split()[1]) - 1
            data = img[pg * psize:(pg + 1) * psize]
            where = f"SQLite file, page {pg + 1}"
        off = data.find(name.encode())
        if off < 0:
            return None
        lo = max(0, (off // 16) * 16 - 32)
        rows = []
        for a in range(lo, min(len(data), lo + 96), 16):
            chunk = data[a:a + 16]
            rows.append({"offset": f"{a:04x}", "hex": " ".join(f"{b:02x}" for b in chunk),
                         "text": "".join(chr(b) if 32 <= b < 127 else "." for b in chunk),
                         "hit": a <= off + len(name) - 1 and off < a + 16})
        return {"where": where, "offset": off, "rows": rows}
    except Exception:
        return None


LINEAGE_SQL = """WITH RECURSIVE tgt(item_id) AS (
    SELECT item_id FROM data_item WHERE subject_id = :sid      -- the person's own items
  UNION
    SELECT e.child_item_id                                     -- + everything derived from them
      FROM lineage_edge e JOIN tgt t ON e.parent_item_id = t.item_id
)
SELECT d.item_id, d.kind, s.store_type, d.store_ref
  FROM data_item d JOIN tgt USING (item_id) JOIN store s USING (store_id)
 ORDER BY d.kind DESC, d.item_id DESC;"""


def api_v2_sql(sid):
    """The recursive lineage query and its live result for the selected patient."""
    w = new_world(preview=True)
    t0 = time.perf_counter()
    rows = closure_for_subject(w.rel, sid)
    ms = (time.perf_counter() - t0) * 1000
    edges = w.rel.query("SELECT COUNT(*) AS n FROM lineage_edge")[0]["n"]
    items = w.rel.query("SELECT COUNT(*) AS n FROM data_item")[0]["n"]
    return {"sql": LINEAGE_SQL.replace(":sid", str(sid)), "ms": ms, "total_items": items, "total_edges": edges,
            "rows": [[r["item_id"], r["kind"], r["store_type"], r["store_ref"]] for r in rows]}


def api_v2_batching():
    """Deadline-aware batching: simulate weeks of erasure requests with three cleanup policies
    (a private in-memory copy, so it is quick and does not touch the shared databases)."""
    sys.path.insert(0, str(Path(__file__).parent / "eval"))
    import eval_b_scheduling as B
    B.make_world = lambda n_patients, seed: make_world(n_patients=n_patients, seed=seed, local=True)
    B.N, B.HORIZON_D, B.RATE = 300, 60, 2.0
    out = []
    for pol in (B.Eager(), B.Periodic(30), B.DeadlineAware(margin_days=1)):
        r = B.simulate(pol)
        out.append({"policy": {"eager": "Clean after every request", "periodic-30d": "Clean once a month",
                               "deadline-aware": "Deadline-aware (ours)"}.get(r["policy"], r["policy"]),
                    "requests": r["requests"], "purges": r["purges"], "seconds": r["purge_s"],
                    "misses": r["misses"], "wait_days": r["exposure_mean_d"]})
    return {"patients": B.N, "days": B.HORIZON_D, "rows": out}


def _residual_counts(rel, rid):
    """Probe results of one request, as the database stores them: {probe_type: [checks, traces]}."""
    rows = rel.query("SELECT p.probe_type, COUNT(*) AS n, "
                     "SUM(CASE WHEN p.residual_found THEN 1 ELSE 0 END) AS bad "
                     "FROM verification_probe p JOIN deletion_task t ON t.task_id = p.task_id "
                     "WHERE t.request_id = ? GROUP BY p.probe_type ORDER BY p.probe_type", (rid,))
    return [{"probe": PROBE_NAME.get(r["probe_type"], r["probe_type"]), "checks": int(r["n"]),
             "traces": int(r["bad"] or 0)} for r in rows]


def _request_row(rel, rid):
    r = rel.query("SELECT request_id, status, logical_at, purged_at FROM erasure_request "
                  "WHERE request_id = ?", (rid,))[0]
    return {k: (str(v) if v is not None else None) for k, v in r.items()}


def _open_other_session():
    import psycopg2
    other = psycopg2.connect(os.environ["PG_DSN"], application_name="report-tool (open transaction)")
    other.cursor().execute("SELECT txid_current()")      # takes a transaction id and keeps it open
    return other


def api_v2_horizon(sid):
    """Version 2: another session holds an open transaction. Run the erasure twice on fresh data:
    (A) purging anyway, without the guard, and (B) with the horizon guard. Return what the
    database itself shows: the blocking session, the request rows, the probe results and the
    raw page bytes."""
    from erasure.physical import scan
    w = new_world()
    if w.rel.kind != "postgres":
        return {"error_hint": "This demo needs the real PostgreSQL database (start the demo with PG_DSN set)."}
    name = w.rel.query("SELECT name FROM data_subject WHERE subject_id = ?", (sid,))[0]["name"]

    # ---- A: no guard (force the purge while the other transaction is open)
    other = _open_other_session()
    eng = ErasureEngine(w.rel, w.docs, w.vecs)
    rid = eng.submit(sid)
    eng.execute_logical(rid)
    eng.purge([rid], force=True)
    pages = scan(w.rel, [name])[name]
    no_guard = {"request": _request_row(w.rel, rid), "probes": _residual_counts(w.rel, rid),
                "name_in_pages": bool(pages), "dump": _page_dump(w.rel, pages, name),
                "certified": bool(w.rel.query("SELECT COUNT(*) AS n FROM audit_proof WHERE request_id = ?",
                                              (rid,))[0]["n"])}
    w.rel.commit()
    other.rollback(); other.close()

    # ---- B: with the horizon guard, on fresh data
    w = new_world()
    other = _open_other_session()
    session = w.rel.query("SELECT pid, application_name, state, "
                          "to_char(xact_start, 'HH24:MI:SS') AS open_for, "
                          "backend_xid::text AS xid, backend_xmin::text AS xmin "
                          "FROM pg_stat_activity WHERE starts_with(application_name, 'report-tool')")
    eng = ErasureEngine(w.rel, w.docs, w.vecs)
    rid = eng.submit(sid)
    eng.execute_logical(rid)
    res = eng.purge([rid])
    blocked = bool(res and res.get("blocked"))
    while_blocked = _request_row(w.rel, rid)
    w.rel.commit()
    other.commit(); other.close()
    res = eng.purge([rid])
    proof = (res or {}).get("proofs", {}).get(rid)
    pages = scan(w.rel, [name])[name]
    guard = {"blocked": blocked, "while_blocked": while_blocked, "request": _request_row(w.rel, rid),
             "probes": _residual_counts(w.rel, rid), "name_in_pages": bool(pages),
             "certified": bool(proof), "proof": proof}
    w.rel.commit()
    return {"name": name, "session": [{k: str(v) for k, v in r.items()} for r in session],
            "no_guard": no_guard, "guard": guard, "certified": bool(proof)}


def api_v2_crash(sid):
    """Version 2: crash in the middle of an erasure, then recover from the intent log.
    Returns the deletion_task table and whether each item still exists in its store,
    right after the crash and after recover()."""
    from erasure.engine import SimulatedCrash, TASK_SQL
    from erasure.verifier import Verifier
    w = new_world()
    name = w.rel.query("SELECT name FROM data_subject WHERE subject_id = ?", (sid,))[0]["name"]
    items = {it["item_id"]: it for it in closure_for_subject(w.rel, sid)}
    ver = Verifier(w.rel, w.docs, w.vecs)
    prints = {i: ver.capture(it) for i, it in items.items()}

    def snapshot(rid):
        rows = []
        for t in w.rel.query(TASK_SQL, (rid,)):
            it = items[t["item_id"]]
            present = dict(ver.probe(it, prints[t["item_id"]], name)).get("id_lookup")
            rows.append({"task": t["task_id"], "store": STORE_NAME[t["store_type"]].split(" (")[0],
                         "kind": t["kind"], "ref": t["store_ref"], "status": t["status"],
                         "present": bool(present)})
        w.rel.commit()
        return rows

    eng = ErasureEngine(w.rel, w.docs, w.vecs)
    rid = eng.submit(sid)
    half = max(1, len(items) // 2)
    count = {"n": 0}

    def point(label):
        eng.trace.append(label)
        if label.startswith("deleted:"):
            count["n"] += 1
            if count["n"] == half:
                raise SimulatedCrash(label)
    eng._point = point
    try:
        eng.execute_logical(rid)
    except SimulatedCrash:
        pass
    w.rel.rollback()
    after_crash = {"request": _request_row(w.rel, rid), "tasks": snapshot(rid),
                   "proofs": w.rel.query("SELECT COUNT(*) AS n FROM audit_proof WHERE request_id = ?", (rid,))[0]["n"]}
    w.rel.commit()

    rec = ErasureEngine(w.rel, w.docs, w.vecs)
    rec.recover()
    s = rec._summary(rid)
    after_recover = {"request": _request_row(w.rel, rid), "tasks": snapshot(rid),
                     "probes": _residual_counts(w.rel, rid), "proof": s["proof"]}
    w.rel.commit()
    return {"name": name, "crashed_after": half, "total": len(items), "after_crash": after_crash,
            "after_recover": after_recover, "certified": bool(s["proof"])}


def api_run(strategy, sid):
    w, eng, sid, nodes, edges, items, results, summary, res = _run(strategy, sid)
    cert = None
    VIEW.clear()
    VIEW.update({"w": w, "label": f"after \"{STRATEGY_NAME[strategy]}\" on patient #{sid}"})
    if strategy == "lineage":
        cert = certificate(w, res, sid)
        _keep_last(w, eng, cert)
    return {"nodes": nodes, "edges": edges, "results": results,
            "order": [it["item_id"] for it in items], "summary": summary, "certificate": cert}


def _keep_last(w, eng, cert):
    LAST.clear()
    LAST.update({"w": w, "eng": eng, "cert": cert,
                 "chain": verify_chain(w.rel)})   # kept in case the world is closed later


def api_compare(sid):
    out = {}
    for s in ("naive", "soft", "lineage"):
        w, eng, sid, *_, summary, res = _run(s, sid)
        out[s] = summary
    # With the shared real databases the three runs replaced any earlier run's data, so the
    # lineage run done here (the last one) becomes the current run everywhere.
    if not (_alive(VIEW["w"]) if VIEW else True) or not (_alive(LAST["w"]) if LAST else True):
        VIEW.clear()
        VIEW.update({"w": w, "label": f"after \"{STRATEGY_NAME['lineage']}\" on patient #{sid}"})
        _keep_last(w, eng, certificate(w, res, sid))
    return out


def api_tamper():
    if not LAST:
        raise ValueError("Run 'Lineage + hard delete' first.")
    if not _alive(LAST["w"]):
        raise ValueError("The data of the last lineage run was replaced by a later run. "
                         "Run 'Lineage + hard delete' again.")
    rel = LAST["w"].rel
    before = [{"proof_id": p, "ok": ok} for p, ok in verify_chain(rel)]
    victim = rel.query("SELECT probe_id FROM verification_probe ORDER BY probe_id LIMIT 1")[0]
    rel.execute("UPDATE verification_probe SET residual_found = ? WHERE probe_id = ?",
                (True, victim["probe_id"]))
    rel.commit()
    after = [{"proof_id": p, "ok": ok} for p, ok in verify_chain(rel)]
    LAST["chain"] = [(a["proof_id"], a["ok"]) for a in after]
    return {"edited_probe": victim["probe_id"], "before": before, "after": after}


def api_reset():
    LAST.clear()
    VIEW.clear()
    return {"ok": True}


DB_TABLES = [("PostgreSQL", t) for t in (
    "data_subject", "patient_record", "store", "data_item", "lineage_edge",
    "erasure_request", "deletion_task", "verification_probe", "audit_proof")]


def api_db():
    """Read-only snapshot of every store, as it is right now in the demo."""
    if VIEW and not _alive(VIEW["w"]):
        VIEW.clear()
    if VIEW:
        w, label = VIEW["w"], VIEW["label"]
    else:
        w, label = new_world(), "fresh data (nothing deleted yet)"
    tables = []
    for store, name in DB_TABLES:                       # fixed whitelist, safe to interpolate
        count = w.rel.query(f"SELECT COUNT(*) AS n FROM {name}")[0]["n"]
        cur = w.rel.execute(f"SELECT * FROM {name} ORDER BY 1 LIMIT 200")
        cols = [d[0] for d in cur.description]
        rows = [list(r) for r in cur.fetchall()]
        flags = [bool(r[cols.index("residual_found")]) if name == "verification_probe" else False
                 for r in rows]
        tables.append({"name": name, "store": store, "count": count, "columns": cols,
                       "rows": rows, "flags": flags})
    for col in ("clinical_notes", "answer_cache", "dept_summary"):
        docs = w.docs.dump(col, 200)
        tables.append({"name": col, "store": "MongoDB", "count": w.docs.count(col),
                       "columns": ["_id", "text"], "rows": [[d["_id"], d["text"]] for d in docs],
                       "flags": [False] * len(docs)})
    vec = sorted(w.vecs.dump(10000), key=lambda v: not v["status"].startswith("tombstoned"))[:200]
    stats = w.vecs.stats()
    tables.append({"name": "vector_index", "store": "Vector index", "count": stats["stored"],
                   "columns": ["vector_id", "status", "first_4_values"],
                   "rows": [[v["vector_id"], v["status"], str(v["first_4_values"])] for v in vec],
                   "flags": [v["status"].startswith("tombstoned") for v in vec]})
    return {"label": label, "downloadable": w.rel.kind == "sqlite", "tables": tables}


def db_download():
    w = VIEW["w"] if VIEW else new_world()
    if w.rel.kind != "sqlite":
        raise ValueError("The relational data is in PostgreSQL: open it with psql or pgAdmin.")
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        dst = sqlite3.connect(path)
        w.rel.conn.backup(dst)
        dst.close()
        with open(path, "rb") as f:
            return f.read()
    finally:
        os.remove(path)


JURISDICTION = {"IN-DPDP": "Digital Personal Data Protection Act, 2023 (India)",
                "EU-GDPR": "General Data Protection Regulation, Article 17 (EU)"}
STORE_NAME = {"postgres": "PostgreSQL (relational)", "mongo": "MongoDB (documents)",
              "vector": "Vector index (embeddings)"}
PROBE_NAME = {"id_lookup": "Identifier lookup", "retrieval": "Content retrieval search",
              "raw_scan": "Raw storage scan", "physical": "Database page scan (after VACUUM)"}
CERT_CSS = """
@page{size:A4;margin:0}
*{box-sizing:border-box}
body{margin:0;background:#e5e7eb;font-family:Georgia,'Times New Roman',serif;color:#0f172a;
 -webkit-print-color-adjust:exact;print-color-adjust:exact}
.tools{width:210mm;margin:14px auto 0;display:flex;gap:10px;justify-content:flex-end;font-family:system-ui,sans-serif}
.tools button,.tools a{border:1px solid #1e3a8a;border-radius:8px;padding:9px 16px;font:600 14px system-ui,sans-serif;
 cursor:pointer;background:#1e3a8a;color:#fff;text-decoration:none}
.tools a{background:#fff;color:#1e3a8a}
.page{width:210mm;height:297mm;margin:14px auto;background:#fff;padding:10mm;box-shadow:0 4px 24px rgba(0,0,0,.15);overflow:hidden}
.frame{border:2.5px solid #1e3a8a;padding:3px;height:100%}
.inner{border:1px solid #b8923a;height:100%;padding:9mm 11mm;position:relative}
.org{text-align:center;font:600 10.5px system-ui,sans-serif;letter-spacing:2.5px;color:#64748b;text-transform:uppercase}
h1{text-align:center;font-size:29px;letter-spacing:1.5px;margin:7px 0 2px;color:#1e3a8a;font-weight:700}
.sub{text-align:center;font-size:13px;color:#475569;font-style:italic}
.rule{height:2px;background:linear-gradient(90deg,transparent,#b8923a,transparent);margin:9px 0 10px}
.certno{display:flex;justify-content:space-between;font:12px system-ui,sans-serif;color:#475569}
.certno b{color:#0f172a}
.lead{text-align:center;font-size:14px;line-height:1.55;margin:11px 4px 12px}
.lead b{color:#1e3a8a}
.seal{position:absolute;left:50%;margin-left:-11.5mm;bottom:14mm;width:23mm;height:23mm;border-radius:50%;border:2px solid #15803d;color:#15803d;
 display:flex;flex-direction:column;align-items:center;justify-content:center;font:700 8px system-ui,sans-serif;letter-spacing:1px;
 transform:rotate(-12deg);background:#f0fdf4}
.seal i{font-style:normal;font-size:20px;line-height:1}
h2{font:700 10.5px system-ui,sans-serif;letter-spacing:1.6px;text-transform:uppercase;color:#1e3a8a;margin:11px 0 4px}
table{width:100%;border-collapse:collapse;font:12px system-ui,sans-serif}
td,th{padding:5px 8px;border-bottom:1px solid #e2e8f0;text-align:left}
th{background:#f1f5f9;font-weight:600;color:#334155}
td.k{width:38%;color:#64748b}
td.n,th.n{text-align:right}
.result{margin:11px 0 2px;padding:9px 12px;border-radius:6px;background:#f0fdf4;border:1px solid #86efac;color:#14532d;
 font:600 13px system-ui,sans-serif;text-align:center}
.result.bad{background:#fef2f2;border-color:#fca5a5;color:#7f1d1d}
.hash{font:11px/1.45 ui-monospace,Consolas,monospace;background:#0f172a;color:#a7f3d0;padding:8px 10px;border-radius:5px;word-break:break-all}
.hl{font:10.5px system-ui,sans-serif;color:#64748b;margin:5px 0 2px}
.method{font:11px/1.5 system-ui,sans-serif;color:#475569;margin-top:4px}
.sign{display:flex;justify-content:space-between;margin-top:14px;font:11px system-ui,sans-serif;color:#475569}
.sign div{width:46%;border-top:1px solid #94a3b8;padding-top:4px;text-align:center}
.foot{position:absolute;left:11mm;right:11mm;bottom:6mm;text-align:center;font:10px/1.4 system-ui,sans-serif;color:#94a3b8}
@media print{body{background:#fff}.tools{display:none}.page{margin:0;box-shadow:none}}
"""


def certificate_html(autoprint=False):
    if not LAST.get("cert") or not LAST["cert"].get("proof"):
        return None
    c, e = LAST["cert"], html.escape
    chain = verify_chain(LAST["w"].rel) if _alive(LAST["w"]) else LAST["chain"]
    chain_ok = bool(chain) and all(ok for _, ok in chain)
    fmt = lambda ts: to_utc(ts).strftime("%d %b %Y, %H:%M:%S UTC")
    number = f"ER-{c['request_id']:06d}-{c['proof'][:8].upper()}"
    stores = "".join(
        f"<tr><td>{e(STORE_NAME[s])}</td><td class='n'>{v['source']}</td><td class='n'>{v['derived']}</td>"
        f"<td class='n'><b>{v['source'] + v['derived']}</b></td></tr>" for s, v in sorted(c["stores"].items()))
    probes = "".join(
        f"<tr><td>{e(PROBE_NAME[t])}</td><td class='n'>{n}</td><td class='n'>{bad}</td>"
        f"<td class='n'>{'None found' if bad == 0 else 'TRACES FOUND'}</td></tr>"
        for t, (n, bad) in sorted(c["probes"].items(),
                                  key=lambda kv: list(PROBE_NAME).index(kv[0])))
    result_cls = "result" if c["residuals"] == 0 and chain_ok else "result bad"
    result = ("VERIFIED: all personal data erased, no residual trace found in any store"
              if c["residuals"] == 0 else "NOT VERIFIED: residual traces remain")
    integrity = ("VALID: the certificate chain recomputes correctly from the stored records"
                 if chain_ok else "INVALID: the stored records no longer match the certificate (tampering detected)")
    intcolor = "#15803d" if chain_ok else "#b91c1c"
    deadline_ok = "Yes, completed within the legal deadline" if c["on_time"] else "No, deadline exceeded"
    tools = ("<div class='tools'><a href='/certificate?download=1'>Save as HTML</a>"
             "<button onclick='window.print()'>Print / Save as PDF</button></div>")
    script = "<script>setTimeout(function(){window.print()},500)</script>" if autoprint else ""
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>Erasure-Certificate-{number}</title><style>{CERT_CSS}</style></head><body>{tools}
<div class="page"><div class="frame"><div class="inner">
<div class="seal"><i>&#10003;</i>VERIFIED<br>ERASURE</div>
<div class="org">Verifiable Right-to-Erasure Engine</div>
<h1>CERTIFICATE OF VERIFIED ERASURE</h1>
<div class="sub">Right to erasure of personal data: {e(JURISDICTION[c['jurisdiction']])}</div>
<div class="rule"></div>
<div class="certno"><span>Certificate No. <b>{number}</b></span><span>Issued <b>{fmt(c['issued_at'])}</b></span></div>
<p class="lead">This certifies that all personal data held about data subject <b>#{c['subject_id']}</b>
(name withheld: replaced by <b>{e(c['name_after'])}</b> in the register) has been erased from
<b>{len(c['stores'])} data stores</b>, including every derived copy found through lineage records,
and that independent post-deletion checks found <b>no residual trace</b>.</p>
<h2>Request details</h2>
<table>
<tr><td class="k">Request number</td><td>#{c['request_id']}</td></tr>
<tr><td class="k">Request received</td><td>{fmt(c['requested_at'])}</td></tr>
<tr><td class="k">Legal deadline</td><td>{fmt(c['deadline'])}</td></tr>
<tr><td class="k">Completed on time</td><td>{e(deadline_ok)}</td></tr>
<tr><td class="k">Items erased / processing time</td><td>{c['tasks']} items &middot; {c['seconds_ms']:.1f} ms</td></tr>
</table>
<h2>Items erased by store</h2>
<table><tr><th>Store</th><th class="n">Original</th><th class="n">Derived copies</th><th class="n">Total</th></tr>{stores}</table>
<h2>Post-deletion verification</h2>
<table><tr><th>Check</th><th class="n">Run</th><th class="n">Traces</th><th class="n">Outcome</th></tr>{probes}</table>
<div class="{result_cls}">{e(result)}</div>
<h2>Tamper-evident proof</h2>
<div class="hl">SHA-256 proof of this request</div><div class="hash">{c['proof']}</div>
<div class="hl">Previous certificate in the chain {'(genesis: first certificate)' if c['prev_hash'] == GENESIS else ''}</div>
<div class="hash" style="color:#cbd5e1">{c['prev_hash']}</div>
<div class="hl">Chain integrity at the time this page was produced:
<b style="color:{intcolor}">{e(integrity)}</b></div>
<div class="method">Method: each proof is the SHA-256 of the previous proof followed by a canonical record of the request,
its deletion tasks and every verification probe. Changing any stored record changes the hash and breaks verification.</div>
<div class="sign"><div>Verifiable Erasure Engine (automated issuer)</div><div>Data Protection Officer</div></div>
<div class="foot">Prototype output generated from synthetic data for an academic DBMS project. Not a legal instrument.</div>
</div></div></div>{script}</body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json", headers=None):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("" if ctype.startswith("application/octet") else "; charset=utf-8"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)


    def _json(self, fn):
        try:
            self._send(200, json.dumps(fn(), default=str))
        except Exception as e:  # shown in the page instead of a silent failure
            if isinstance(e, DatabaseBusy):
                print("\n" + str(e) + "\n")
            else:
                traceback.print_exc()
            self._send(500, json.dumps({"error": str(e)}))

    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            self._send(200, UI_FILE.read_bytes(), "text/html")
        elif u.path == "/api/state":
            self._json(api_state)
        elif u.path == "/api/lineage":
            sid = int(parse_qs(u.query)["subject"][0])
            self._json(lambda: api_lineage(sid))
        elif u.path == "/api/db":
            self._json(api_db)
        elif u.path == "/api/db/download":
            try:
                self._send(200, db_download(), "application/octet-stream",
                           {"Content-Disposition": 'attachment; filename="erasure_demo.db"'})
            except Exception as ex:
                self._send(400, json.dumps({"error": str(ex)}))
        elif u.path == "/certificate":
            q = parse_qs(u.query)
            page = certificate_html(autoprint="print" in q)
            if page is None:
                self._send(404, "<h3 style='font-family:sans-serif'>No certificate yet. "
                                "Run 'Lineage + hard delete' first, then try again.</h3>", "text/html")
            elif "download" in q:
                self._send(200, page, "text/html", {
                    "Content-Disposition": f'attachment; filename="erasure_certificate_{LAST["cert"]["request_id"]:06d}.html"'})
            else:
                self._send(200, page, "text/html")
        else:
            self._send(404, json.dumps({"error": "not found"}))

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        if self.path == "/api/run":
            self._json(lambda: api_run(body["strategy"], int(body["subject"])))
        elif self.path == "/api/compare":
            self._json(lambda: api_compare(int(body["subject"])))
        elif self.path == "/api/tamper":
            self._json(api_tamper)
        elif self.path == "/api/v2/baseline":
            self._json(lambda: api_v2_baseline(body["mode"], int(body["subject"])))
        elif self.path == "/api/v2/horizon":
            self._json(lambda: api_v2_horizon(int(body["subject"])))
        elif self.path == "/api/v2/sql":
            self._json(lambda: api_v2_sql(int(body["subject"])))
        elif self.path == "/api/v2/batching":
            self._json(api_v2_batching)
        elif self.path == "/api/v2/crash":
            self._json(lambda: api_v2_crash(int(body["subject"])))
        elif self.path == "/api/reset":
            self._json(api_reset)
        elif self.path == "/api/dataset":
            self._json(lambda: api_dataset(body["dataset"]))
        else:
            self._send(404, json.dumps({"error": "not found"}))


_WORK = threading.Lock()   # one database action at a time; connections are served in parallel


def _serialised(method):
    def run(self):
        with _WORK:
            try:
                method(self)
            finally:
                _end_transactions()
    return run


Handler.do_GET = _serialised(Handler.do_GET)
Handler.do_POST = _serialised(Handler.do_POST)


def main():
    server = None
    # On a host such as Render, PORT is set and the server must listen on all interfaces.
    hosted = bool(os.getenv("PORT"))
    host = "0.0.0.0" if hosted else "127.0.0.1"
    ports = [int(os.environ["PORT"])] if hosted else range(8765, 8776)
    for port in ports:
        try:
            # One thread per connection, so an idle browser connection (browsers open spare ones)
            # cannot block the demo; the actual work is serialised by _WORK.
            server = ThreadingHTTPServer((host, port), Handler)
            server.daemon_threads = True
            break
        except OSError:
            continue
    if server is None:
        sys.exit("No free port between 8765 and 8775.")
    url = f"http://127.0.0.1:{server.server_port}"
    print(f"Erasure engine demo running at {url}   (press Ctrl+C to stop)", flush=True)
    if not hosted:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
