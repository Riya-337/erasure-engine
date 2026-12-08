"""Cascading erasure engine: two phases, crash-safe.

Phase 1, LOGICAL erasure (execute_logical), run as soon as a request arrives:
  plan     -> one transaction writes every DELETION_TASK (status 'pending') together with
              the verifier fingerprints and the subject name in ERASURE_SCRATCH. This is the
              intent log: after a crash, recover() knows exactly what is left to do and can
              still verify items that were already deleted.            (contribution C)
  delete   -> each task is applied to its store. Store operations are idempotent, so a
              task interrupted between "delete" and "mark done" is simply redone.
  verify   -> identifier and retrieval probes; scrub the name; status 'logical'.
              From here on the data is unreachable through every query path, but bytes
              may still exist (tombstoned vectors, dead tuples, free pages).

Phase 2, PHYSICAL purge (purge), run for a BATCH of requests:
  vector index rebuild without the tombstoned rows, relational storage sanitization
  (VACUUM), physical probes on raw storage (contribution A), then one audit proof per
  request and secure deletion of the scratch rows. Rebuild and VACUUM cost grows with
  the store size, not with the number of requests, so scheduler.py decides when to run
  a batch so that every legal deadline is still met.                    (contribution B)

execute() = both phases for one request (the original, eager behaviour).
"""
import hashlib
import os
import time
from datetime import datetime, timedelta, timezone

import numpy as np

from .lineage import closure_for_subject, to_utc
from .physical import horizon_blockers, sanitize, scan, secure_delete
from .proof import issue_proof
from .verifier import Verifier

# Only these relational tables may be touched by the engine (guards the f-string SQL).
ALLOWED_TABLES = {"patient_record"}

TASK_SQL = """
    SELECT t.task_id, t.status, d.item_id, d.subject_id, d.kind, d.store_ref,
           s.store_type, s.delete_mode
      FROM deletion_task t
      JOIN data_item d ON d.item_id = t.item_id
      JOIN store s ON s.store_id = d.store_id
     WHERE t.request_id = ?
     ORDER BY t.task_id"""


class SimulatedCrash(Exception):
    """Raised at a named crash point to emulate the process dying (fault injection)."""


def utcnow():
    return datetime.now(timezone.utc)


# ---- scratch encoding ---------------------------------------------------------------
# Payloads are XOR-masked with a per-request random key. The point is NOT secrecy (the key
# sits next to the payload); it is that the physical probe, which searches raw pages for
# the subject's name, must not find the engine's own scratch copy. Scratch rows are
# removed with secure deletion when the request completes.
def _mask(data, key):
    out, i = bytearray(), 0
    while len(out) < len(data):
        out += hashlib.sha256(key + i.to_bytes(8, "big")).digest()
        i += 1
    return bytes(a ^ b for a, b in zip(data, out))


def _encode_fp(fp):
    if fp is None:
        return None
    if isinstance(fp, str):
        return b"T" + fp.encode("utf-8")
    return b"V" + np.asarray(fp, dtype=np.float32).tobytes()


def _decode_fp(raw):
    if raw is None:
        return None
    if raw[:1] == b"T":
        return raw[1:].decode("utf-8")
    return np.frombuffer(raw[1:], dtype=np.float32).copy()


class ErasureEngine:
    def __init__(self, rel, docs, vecs, sanitize_mode="full", clock=utcnow, crash_at=None):
        self.rel, self.docs, self.vecs = rel, docs, vecs
        self.verifier = Verifier(rel, docs, vecs)
        self.sanitize_mode = sanitize_mode
        self.clock = clock
        self.crash_at = crash_at     # name of the crash point to fail at (tests only)
        self.trace = []              # crash points passed, in order

    def _point(self, name):
        self.trace.append(name)
        if name == self.crash_at:
            raise SimulatedCrash(name)

    def _ts(self):
        return self.clock().isoformat()

    # ---- request intake ---------------------------------------------------------------
    def submit(self, subject_id, deadline_days=30):
        t = self.clock()
        rid = self.rel.insert(
            "INSERT INTO erasure_request (subject_id, requested_at, deadline, status) "
            "VALUES (?, ?, ?, 'received') RETURNING request_id",
            (subject_id, t.isoformat(), (t + timedelta(days=deadline_days)).isoformat()))
        self.rel.commit()
        return rid

    # ---- phase 1: logical erasure -------------------------------------------------------
    def _plan(self, rid, sid):
        """Write the whole deletion plan and the fingerprints in ONE transaction.
        Idempotent: if the plan exists (we are recovering), it is reused."""
        rel = self.rel
        if rel.query("SELECT 1 AS x FROM deletion_task WHERE request_id = ? LIMIT 1", (rid,)):
            return
        name = rel.query("SELECT name FROM data_subject WHERE subject_id = ?", (sid,))[0]["name"]
        key = os.urandom(16)
        rel.execute("INSERT INTO erasure_scratch (request_id, item_id, mask_key, payload) "
                    "VALUES (?, NULL, ?, ?)", (rid, key, _mask(name.encode("utf-8"), key)))
        for it in closure_for_subject(rel, sid):
            rel.execute("INSERT INTO deletion_task (request_id, item_id, status) "
                        "VALUES (?, ?, 'pending')", (rid, it["item_id"]))
            fp = _encode_fp(self.verifier.capture(it))
            rel.execute("INSERT INTO erasure_scratch (request_id, item_id, mask_key, payload) "
                        "VALUES (?, ?, ?, ?)",
                        (rid, it["item_id"], key, _mask(fp, key) if fp is not None else None))
        rel.execute("UPDATE erasure_request SET status = 'running' WHERE request_id = ?", (rid,))
        rel.commit()

    def _scratch(self, rid):
        """-> (subject name, {item_id: fingerprint}) read back from the intent log."""
        name, fps = None, {}
        for r in self.rel.query("SELECT item_id, mask_key, payload FROM erasure_scratch "
                                "WHERE request_id = ?", (rid,)):
            raw = _mask(r["payload"], r["mask_key"]) if r["payload"] is not None else None
            if r["item_id"] is None:
                name = raw.decode("utf-8")
            else:
                fps[r["item_id"]] = _decode_fp(raw)
        return name, fps

    def _delete_logical(self, it):
        a, b = it["store_ref"].split(":", 1)
        t = it["store_type"]
        if t == "postgres":
            assert a in ALLOWED_TABLES, a
            self.rel.execute(f"DELETE FROM {a} WHERE record_id = ?", (int(b),))
        elif t == "mongo":
            self.docs.delete(a, b)
        elif t == "vector":
            self.vecs.soft_delete([int(b)])   # unreachable now; bytes go in the purge

    def execute_logical(self, rid):
        rel = self.rel
        req = rel.query("SELECT * FROM erasure_request WHERE request_id = ?", (rid,))[0]
        if req["status"] in ("logical", "completed", "failed"):
            return self._summary(rid)
        sid = req["subject_id"]
        self._plan(rid, sid)
        self._point("after_plan")
        name, fps = self._scratch(rid)

        tasks = rel.query(TASK_SQL, (rid,))
        for it in tasks:
            if it["status"] == "done":
                continue
            t0 = time.perf_counter()
            try:
                self._delete_logical(it)
                ok = True
            except SimulatedCrash:
                raise
            except Exception:
                ok = False
            if it["store_type"] != "postgres":
                # external store already changed, governance DB not yet: the window C covers
                self._point(f"deleted:{it['task_id']}")
            ms = (time.perf_counter() - t0) * 1000
            rel.execute("UPDATE deletion_task SET status = ?, attempts = attempts + 1, "
                        "time_ms = ? WHERE task_id = ?",
                        ("done" if ok else "failed", round(ms, 3), it["task_id"]))
            rel.commit()          # a relational delete commits atomically with its task
            self._point(f"marked:{it['task_id']}")

        if rel.query("SELECT COUNT(*) AS n FROM deletion_task WHERE request_id = ? "
                     "AND status <> 'done'", (rid,))[0]["n"]:
            return self._summary(rid)     # a store is failing: stays 'running' for recover()

        # verify (logical probes), scrub the name, advance status: one transaction
        residual = 0
        for it in rel.query(TASK_SQL, (rid,)):
            for ptype, r in self.verifier.probe_logical(it, fps.get(it["item_id"]), name):
                rel.execute("INSERT INTO verification_probe (task_id, probe_type, residual_found) "
                            "VALUES (?, ?, ?)", (it["task_id"], ptype, bool(r)))
                residual += bool(r)
        rel.execute("UPDATE data_subject SET name = '[erased]' WHERE subject_id = ?", (sid,))
        rel.execute("UPDATE erasure_request SET status = ?, logical_at = ? WHERE request_id = ?",
                    ("logical" if residual == 0 else "failed", self._ts(), rid))
        self._point("before_logical_commit")
        rel.commit()
        self._point("after_logical_commit")
        return self._summary(rid)

    # ---- phase 2: physical purge (batched) ----------------------------------------------
    def pending_purge(self):
        return self.rel.query("SELECT request_id, deadline, logical_at FROM erasure_request "
                              "WHERE status = 'logical' ORDER BY deadline")

    MAX_PURGE_ATTEMPTS = 3

    def purge(self, request_ids, policy="eager", force=False):
        """Physically purge a batch of logically-erased requests and certify each one.
        Safe to re-run after a crash at any point (every step is idempotent and the
        certificates are written in one final transaction).

        Horizon guard (PostgreSQL): if another session holds an open transaction, VACUUM
        cannot remove the erased tuples, so the purge is postponed (requests stay
        'logical') and the blocking sessions are returned. force=True purges anyway
        (the physical probes will then fail the affected requests)."""
        rel = self.rel
        rids = [r for r in request_ids
                if rel.query("SELECT status FROM erasure_request WHERE request_id = ?",
                             (r,))[0]["status"] == "logical"]
        if not rids:
            return None
        blockers = horizon_blockers(rel)
        if blockers and not force:
            return {"batch_id": None, "proofs": {}, "seconds": 0.0, "blocked": blockers}
        self._point("purge_start")
        t0 = time.perf_counter()
        scratch = {rid: self._scratch(rid) for rid in rids}
        tasks = {rid: rel.query(TASK_SQL, (rid,)) for rid in rids}
        rel.commit()      # our own open snapshot would also stop VACUUM removing tuples

        vec_ids = [int(it["store_ref"].split(":", 1)[1]) for rid in rids for it in tasks[rid]
                   if it["store_type"] == "vector" and it["delete_mode"] == "hard"]
        self.purge_attempts = 0
        for attempt in range(self.MAX_PURGE_ATTEMPTS):
            self.purge_attempts = attempt + 1
            # 1. vector index: one rebuild for the whole batch
            self.vecs.purge(vec_ids)
            self._point("after_vector_purge")
            # 2. document store: the in-memory stand-in frees bytes on delete; MongoDB compacts
            if getattr(self.docs, "kind", "") == "mongodb":
                for col in self.docs.collections():
                    try:
                        self.docs.db.command("compact", col)
                    except Exception:
                        pass
            # 3. relational store: remove dead row versions and free-page residue
            sanitize(rel, self.sanitize_mode)
            self._point("after_sanitize")
            # 4. physical probes
            hits = scan(rel, [scratch[rid][0] for rid in rids])
            ghosts = self.verifier.ghost_vectors(                 # one page pass for the batch
                [it for rid in rids for it in tasks[rid]],
                {k: v for rid in rids for k, v in scratch[rid][1].items()})
            rel.commit()
            residue = any(hits.get(scratch[rid][0]) for rid in rids) or any(ghosts.values())
            # A snapshot taken between the horizon guard and VACUUM (typically an autovacuum
            # ANALYZE) keeps dead tuples alive for this one pass. That is transient: wait for
            # the horizon to clear and purge again; persistent residue fails the request.
            if not residue or self.sanitize_mode != "full" or attempt + 1 == self.MAX_PURGE_ATTEMPTS:
                break
            horizon_blockers(rel, wait_s=10.0)

        # certificates, all in one transaction
        bid = rel.insert("INSERT INTO purge_batch (policy, started_at, n_requests) "
                         "VALUES (?, ?, ?) RETURNING batch_id", (policy, self._ts(), len(rids)))
        out = {}
        for rid in rids:
            name, fps = scratch[rid]
            residual = 0
            for it in tasks[rid]:
                for ptype, r in self.verifier.probe_physical(it, fps.get(it["item_id"]),
                                                             bool(hits.get(name)),
                                                             ghosts.get(it["item_id"])):
                    rel.execute("INSERT INTO verification_probe (task_id, probe_type, "
                                "residual_found) VALUES (?, ?, ?)", (it["task_id"], ptype, bool(r)))
                    residual += bool(r)
            issued = self.clock()
            if residual == 0:
                rel.execute("UPDATE erasure_request SET status = 'completed', purged_at = ?, "
                            "batch_id = ? WHERE request_id = ?", (issued.isoformat(), bid, rid))
                out[rid] = issue_proof(rel, rid, issued.isoformat())
            else:
                rel.execute("UPDATE erasure_request SET status = 'failed', batch_id = ? "
                            "WHERE request_id = ?", (bid, rid))
                out[rid] = None
        # 5. secure removal of the scratch copies (zeroed on SQLite; small VACUUM FULL on PG)
        prev = secure_delete(rel, True)
        for rid in rids:
            rel.execute("DELETE FROM erasure_scratch WHERE request_id = ?", (rid,))
        rel.execute("UPDATE purge_batch SET time_ms = ? WHERE batch_id = ?",
                    (round((time.perf_counter() - t0) * 1000, 3), bid))
        self._point("before_purge_commit")
        rel.commit()
        secure_delete(rel, prev)
        if rel.kind == "postgres":
            rel.maintenance("VACUUM FULL erasure_scratch")
        self._point("after_purge_commit")
        return {"batch_id": bid, "proofs": out, "seconds": time.perf_counter() - t0,
                "blocked": []}

    # ---- recovery -----------------------------------------------------------------------
    def recover(self, purge=True):
        """Resume every request a crash left behind: unfinished logical erasures are
        replayed from their deletion plan, and (optionally) logically-erased requests
        are purged. Returns the request ids that were touched."""
        self.rel.rollback()
        todo = [r["request_id"] for r in self.rel.query(
            "SELECT request_id FROM erasure_request WHERE status IN ('received', 'running') "
            "ORDER BY request_id")]
        for rid in todo:
            self.execute_logical(rid)
        if purge:
            waiting = [r["request_id"] for r in self.pending_purge()]
            self.purge(waiting, policy="recovery")
            todo += waiting
        return sorted(set(todo))

    # ---- both phases, one request (original behaviour) ------------------------------------
    def execute(self, request_id):
        started = time.perf_counter()
        self.execute_logical(request_id)
        self.purge([request_id])
        res = self._summary(request_id)
        res["seconds"] = time.perf_counter() - started
        return res

    def _summary(self, rid):
        rel = self.rel
        req = rel.query("SELECT * FROM erasure_request WHERE request_id = ?", (rid,))[0]
        n = rel.query("SELECT COUNT(*) AS n FROM deletion_task WHERE request_id = ?", (rid,))[0]["n"]
        failed = rel.query("SELECT COUNT(*) AS n FROM deletion_task WHERE request_id = ? "
                           "AND status <> 'done'", (rid,))[0]["n"]
        residuals = rel.query("SELECT COUNT(*) AS n FROM verification_probe p JOIN deletion_task t "
                              "ON t.task_id = p.task_id WHERE t.request_id = ? AND p.residual_found",
                              (rid,))[0]["n"]
        proof = rel.query("SELECT proof_hash, issued_at FROM audit_proof WHERE request_id = ?", (rid,))
        on_time = bool(proof) and to_utc(proof[0]["issued_at"]) <= to_utc(req["deadline"])
        return {"request_id": rid, "status": req["status"], "items": n, "residuals": residuals,
                "failed_tasks": failed, "proof": proof[0]["proof_hash"] if proof else None,
                "on_time": on_time, "seconds": 0.0}
