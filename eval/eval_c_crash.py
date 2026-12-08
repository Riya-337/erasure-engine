"""Evaluation C: crash consistency of the erasure itself (exhaustive fault injection).

For several subjects (with different lineage shapes, including shared summaries) we crash
the engine at EVERY crash point it passes (`engine.trace`), then start a fresh engine on the
same stores and call recover(). A run is correct when:
  * the request ends 'completed' with an audit proof and 0 residual traces
  * the audit chain verifies
  * no scratch rows remain and the name is not in the relational pages
  * everyone else's data is untouched (same row/document/vector counts as a clean run)

Baseline: the first-half engine (engine_legacy.py: no intent log, one phase). We crash it
after its k-th store deletion; the best an operator can then do is submit the request
again. Outcomes:
  correct            certificate, and every item was really verified
  unverified cert    certificate issued although some probes had nothing to search for
                     (the content was deleted before the crash, so its fingerprint was lost)
  retry crashes      the retry raises an error, request stuck
  no certificate     retry finished but could not certify

The crash is simulated in-process: an exception at the crash point, then rollback of the
uncommitted relational transaction (what PostgreSQL does when the client dies). The
document and vector stores keep whatever was applied, as an external store would.

Run:  python eval/eval_c_crash.py [--quick]
"""
import sys
import time

from common import save, table

from erasure import engine_legacy
from erasure.engine import ErasureEngine, SimulatedCrash
from erasure.lineage import closure_for_subject
from erasure.physical import scan
from erasure.proof import verify_chain
from erasure.world import make_world

QUICK = "--quick" in sys.argv
SUBJECTS = [3, 7] if QUICK else [0, 3, 7, 12, 19]


def counts(w):
    return (w.rel.query("SELECT COUNT(*) AS n FROM patient_record")[0]["n"],
            w.docs.count(), w.vecs.stats()["stored"])


def reference(idx):
    """Clean run: crash points passed and the store sizes after a correct erasure."""
    w = make_world()
    e = ErasureEngine(w.rel, w.docs, w.vecs)
    e.execute(e.submit(w.subjects[idx]))
    return e.trace, counts(w)


def crash_new(idx, point, ref_counts):
    w = make_world()
    sid = w.subjects[idx]
    name = w.rel.query("SELECT name FROM data_subject WHERE subject_id = ?", (sid,))[0]["name"]
    e = ErasureEngine(w.rel, w.docs, w.vecs, crash_at=point)
    rid = e.submit(sid)
    try:
        e.execute(rid)
        return "no crash"
    except SimulatedCrash:
        w.rel.rollback()
    e2 = ErasureEngine(w.rel, w.docs, w.vecs)          # "restarted process"
    e2.recover()
    s = e2._summary(rid)
    ok = (s["status"] == "completed" and s["proof"] and s["residuals"] == 0
          and all(v for _, v in verify_chain(w.rel))
          and not w.rel.query("SELECT 1 AS x FROM erasure_scratch")
          and not scan(w.rel, [name])[name]
          and counts(w) == ref_counts)
    return "correct" if ok else f"WRONG {s}"


class _Crash(BaseException):   # not caught by the engine's "except Exception"
    pass


def crash_legacy(idx, k):
    """Crash the legacy engine after its k-th store deletion, then retry the request."""
    w = make_world()
    sid = w.subjects[idx]
    e = engine_legacy.ErasureEngine(w.rel, w.docs, w.vecs)
    real, n = e._delete_item, [0]

    def failing(it):
        real(it)
        n[0] += 1
        if n[0] == k:
            raise _Crash()
    e._delete_item = failing
    try:
        e.execute(e.submit(sid))
        return None                                    # fewer than k deletions
    except _Crash:
        w.rel.rollback()
    e2 = engine_legacy.ErasureEngine(w.rel, w.docs, w.vecs)
    items = closure_for_subject(w.rel, sid)
    unverifiable = 0
    for it in items:                                   # what the retry's verifier can see
        try:
            fp = e2.verifier.capture(it)
        except Exception:
            fp = None
        unverifiable += it["store_type"] != "postgres" and fp is None
    try:
        res = e2.execute(e2.submit(sid))
    except Exception as ex:
        return f"retry crashes ({type(ex).__name__})"
    if not res["proof"]:
        return "no certificate"
    return "unverified cert" if unverifiable else "correct"


def main():
    rows, overhead = [], []
    for idx in SUBJECTS:
        trace, ref = reference(idx)
        new = [crash_new(idx, p, ref) for p in trace]
        wrong = [(p, r) for p, r in zip(trace, new) if r != "correct"]
        assert not wrong, wrong
        w0 = make_world()
        n_items = len(closure_for_subject(w0.rel, w0.subjects[idx]))
        legacy = [r for r in (crash_legacy(idx, k) for k in range(1, n_items + 1)) if r]
        tally = lambda xs, key: sum(x.startswith(key) for x in xs)
        rows.append({"subject_index": idx, "items": n_items,
                     "new_crash_points": len(trace), "new_correct": new.count("correct"),
                     "legacy_crash_points": len(legacy),
                     "legacy_correct": tally(legacy, "correct"),
                     "legacy_unverified_cert": tally(legacy, "unverified"),
                     "legacy_retry_crashes": tally(legacy, "retry crashes"),
                     "legacy_no_cert": tally(legacy, "no certificate")})
        # clean-run cost: legacy vs the full new pipeline (intent log + batched purge + page scan)
        for cls, label in ((engine_legacy.ErasureEngine, "legacy"), (ErasureEngine, "new: log + purge + scan")):
            w = make_world()
            e = cls(w.rel, w.docs, w.vecs)
            t0 = time.perf_counter()
            e.execute(e.submit(w.subjects[idx]))
            overhead.append({"subject_index": idx, "engine": label,
                             "ms": (time.perf_counter() - t0) * 1000})
    table(rows)
    print("\nclean-run time per request (ms):")
    table(overhead)
    print("\nsaved", save("c_crash", rows), save("c_overhead", overhead))


if __name__ == "__main__":
    main()
