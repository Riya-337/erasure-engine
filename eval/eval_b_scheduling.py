"""Evaluation B: when to purge. Eager vs periodic vs deadline-aware batching.

Discrete-event simulation on the REAL engine and stores, with a virtual clock:
erasure requests arrive as a Poisson process over a horizon of H days; each one is
logically erased on arrival (unreachable immediately); the policy decides when to run the
physical purge. Every purge is the real one (vector rebuild + VACUUM + probes + proofs).

Deadline mix (synthetic scenario, not a legal claim): 70% of requests get 30 days
(GDPR Art. 12(3) "within one month"), 30% get 7 days (an urgent/contractual SLA).

Metrics
  purges            physical purge runs (= vector index rebuilds + VACUUMs)
  purge_s           total measured purge time
  misses            requests whose certificate came after their deadline
  exposure_*_d      days between logical erasure and physical removal (bytes on disk)
  dead_frac_*       fraction of tombstoned vectors in the index (query cost, and in a
                    real HNSW index a recall risk; measure that with hnswlib/pgvector)

Run:  python eval/eval_b_scheduling.py [--quick]
"""
import random
import sys
from datetime import datetime, timedelta, timezone

import numpy as np

from common import save, table

from erasure.engine import ErasureEngine
from erasure.lineage import to_utc
from erasure.scheduler import DeadlineAware, Eager, Periodic, PurgeScheduler
from erasure.world import make_world

QUICK = "--quick" in sys.argv
N = 400 if QUICK else 1500
HORIZON_D = 60 if QUICK else 120
RATE = 2.0 if QUICK else 3.0           # requests per day
TICK = timedelta(hours=6)
START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def policies():
    return [Eager(), Periodic(7), Periodic(30), DeadlineAware(margin_days=1),
            DeadlineAware(margin_days=1, max_exposure_days=7)]


def arrivals(seed):
    rng = random.Random(seed)
    t, out = 0.0, []
    while True:
        t += rng.expovariate(RATE)
        if t >= HORIZON_D:
            return out
        out.append((START + timedelta(days=t), 7 if rng.random() < 0.3 else 30))


def simulate(policy, seed=5):
    w = make_world(n_patients=N, seed=seed)
    clock = {"now": START}
    eng = ErasureEngine(w.rel, w.docs, w.vecs, clock=lambda: clock["now"])
    sched = PurgeScheduler(eng, policy)
    rng = random.Random(seed)
    queue = arrivals(seed)[:len(w.subjects)]
    subjects = rng.sample(w.subjects, len(queue))
    dead = []
    t, i = START, 0
    end = START + timedelta(days=HORIZON_D)
    while t <= end:
        while i < len(queue) and queue[i][0] <= t:
            clock["now"] = queue[i][0]
            eng.execute_logical(eng.submit(subjects[i], deadline_days=queue[i][1]))
            sched.tick(clock["now"])            # policies may also act on an arrival
            i += 1
        clock["now"] = t
        sched.tick(t)
        st = w.vecs.stats()
        dead.append(st["tombstoned"] / st["stored"])
        t += TICK

    reqs = w.rel.query("SELECT deadline, logical_at, purged_at, status FROM erasure_request")
    misses, exposure = 0, []
    for r in reqs:
        dl = to_utc(r["deadline"])
        if r["purged_at"] is None:
            misses += dl <= end                 # still waiting although the deadline passed
            continue
        misses += to_utc(r["purged_at"]) > dl
        exposure.append((to_utc(r["purged_at"]) - to_utc(r["logical_at"])).total_seconds() / 86400)
    bad = sum(r["status"] == "failed" for r in reqs)
    exp = np.array(exposure) if exposure else np.zeros(1)
    return {"policy": policy.name, "requests": len(reqs), "purges": len(sched.batches),
            "purge_s": sum(b["seconds"] for b in sched.batches), "misses": misses,
            "failed": bad, "exposure_mean_d": float(exp.mean()),
            "exposure_p95_d": float(np.percentile(exp, 95)), "exposure_max_d": float(exp.max()),
            "dead_frac_mean": float(np.mean(dead)), "dead_frac_max": float(np.max(dead))}


def main():
    print(f"{N} subjects, {HORIZON_D} days, {RATE} requests/day, tick {TICK}")
    rows = [simulate(p) for p in policies()]
    table(rows)
    print("\nsaved", save("b_scheduling", rows))
    by = {r["policy"]: r for r in rows}
    for name in ("deadline-aware", "deadline-aware-exp7d", "eager"):
        assert by[name]["misses"] == 0 and by[name]["failed"] == 0, by[name]
    assert by["deadline-aware"]["purges"] < by["eager"]["purges"]
    assert by["deadline-aware-exp7d"]["exposure_max_d"] <= 7.5


if __name__ == "__main__":
    main()
