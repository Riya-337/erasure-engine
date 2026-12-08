"""BASELINE for eval_c_crash.py: the first-half engine, unchanged (no intent log, no
recovery, single phase). The real engine is engine.py.

Part 2: cascading erasure engine.

submit()  -> creates an ERASURE_REQUEST with a legal deadline
execute() -> walks the lineage graph, hard-deletes each item in its own store, runs the
             verifier, records tasks/probes, and issues the audit proof only if no
             residual trace was found anywhere.
"""
import time
from datetime import datetime, timedelta, timezone

from .lineage import closure_for_subject, now, to_utc
from .proof import issue_proof
from .verifier import Verifier

# Only these relational tables may be touched by the engine (guards the f-string SQL).
ALLOWED_TABLES = {"patient_record"}


class ErasureEngine:
    def __init__(self, rel, docs, vecs):
        self.rel, self.docs, self.vecs = rel, docs, vecs
        self.verifier = Verifier(rel, docs, vecs)

    def submit(self, subject_id, deadline_days=30):
        t = datetime.now(timezone.utc)
        rid = self.rel.insert(
            "INSERT INTO erasure_request (subject_id, requested_at, deadline, status) "
            "VALUES (?, ?, ?, 'received') RETURNING request_id",
            (subject_id, t.isoformat(), (t + timedelta(days=deadline_days)).isoformat()))
        self.rel.commit()
        return rid

    def _delete_item(self, it):
        a, b = it["store_ref"].split(":", 1)
        t, mode = it["store_type"], it["delete_mode"]
        if t == "postgres":
            assert a in ALLOWED_TABLES, a
            self.rel.execute(f"DELETE FROM {a} WHERE record_id = ?", (int(b),))
        elif t == "mongo":
            self.docs.delete(a, b)
        elif t == "vector":
            (self.vecs.hard_delete if mode == "hard" else self.vecs.soft_delete)([int(b)])

    def execute(self, request_id):
        rel = self.rel
        req = rel.query("SELECT * FROM erasure_request WHERE request_id = ?", (request_id,))[0]
        sid = req["subject_id"]
        name = rel.query("SELECT name FROM data_subject WHERE subject_id = ?", (sid,))[0]["name"]
        rel.execute("UPDATE erasure_request SET status = 'running' WHERE request_id = ?",
                    (request_id,))

        started = time.perf_counter()
        items = closure_for_subject(rel, sid)                     # 1. lineage walk
        prints = {it["item_id"]: self.verifier.capture(it) for it in items}

        residual_total = 0
        for it in items:                                          # 2. delete (children first)
            tid = rel.insert(
                "INSERT INTO deletion_task (request_id, item_id, status) "
                "VALUES (?, ?, 'pending') RETURNING task_id", (request_id, it["item_id"]))
            t0 = time.perf_counter()
            try:
                self._delete_item(it)
                status = "done"
            except Exception:
                status = "failed"
            ms = (time.perf_counter() - t0) * 1000
            rel.execute("UPDATE deletion_task SET status = ?, time_ms = ? WHERE task_id = ?",
                        (status, round(ms, 3), tid))
            it["_task"] = tid

        # Scrub the subject's name. The subject row stays (pseudonymous id) so the
        # audit trail remains valid, but it no longer identifies a person.
        scrubbed = "[erased]"
        rel.execute("UPDATE data_subject SET name = ? WHERE subject_id = ?", (scrubbed, sid))

        for it in items:                                          # 3. verify every store
            for ptype, residual in self.verifier.probe(it, prints[it["item_id"]], name):
                rel.execute("INSERT INTO verification_probe (task_id, probe_type, residual_found) "
                            "VALUES (?, ?, ?)", (it["_task"], ptype, bool(residual)))
                residual_total += bool(residual)

        failed = rel.query("SELECT COUNT(*) AS n FROM deletion_task "
                           "WHERE request_id = ? AND status <> 'done'", (request_id,))[0]["n"]
        elapsed = time.perf_counter() - started
        issued = now()
        if residual_total == 0 and failed == 0:                   # 4. certificate
            rel.execute("UPDATE erasure_request SET status = 'completed' WHERE request_id = ?",
                        (request_id,))
            proof = issue_proof(rel, request_id, issued)
        else:
            rel.execute("UPDATE erasure_request SET status = 'failed' WHERE request_id = ?",
                        (request_id,))
            proof = None
        rel.commit()

        on_time = to_utc(issued) <= to_utc(req["deadline"])
        return {"request_id": request_id, "items": len(items), "residuals": residual_total,
                "failed_tasks": failed, "proof": proof, "on_time": on_time,
                "seconds": elapsed}
