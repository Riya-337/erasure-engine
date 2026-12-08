"""Contribution B: deadline-aware batched purging.

Logical erasure happens immediately, so the data is unreachable at once. The physical
purge (vector index rebuild + VACUUM + raw-storage probes) costs time proportional to
the store size, whatever the number of requests in it. The law gives a deadline (for
example 30 days under GDPR Art. 12(3)), so purges can be batched: fewer rebuilds, at the
price of bytes lingering on disk for longer ("exposure window").

A policy looks at the queue of logically-erased requests and decides when to purge.

  Eager            purge every request immediately (one rebuild per request)
  Periodic(T)      purge everything every T days, deadline-blind
  DeadlineAware    purge when the most urgent request's slack (deadline - now - the
                   estimated purge duration) falls below a safety margin, or when the
                   oldest request has waited `max_exposure` days, or the queue reaches
                   `max_batch`, or tombstones exceed `max_dead_frac` of the vector index
                   (tombstones slow queries and, in HNSW, degrade recall)

The purge duration estimate is a least-squares fit, updated after every purge, of
measured purge time against store size (rows + vectors); it matters when the store is
large enough for a purge to take hours (VACUUM FULL on a large table).
"""
from datetime import timedelta

from .lineage import to_utc


class CostModel:
    """purge_seconds ~= a + b * store_size, refitted online."""

    def __init__(self):
        self.obs = []

    def add(self, size, seconds):
        self.obs.append((size, seconds))

    def predict(self, size):
        if not self.obs:
            return 0.0
        if len(self.obs) == 1:
            return self.obs[0][1]
        n = len(self.obs)
        mx = sum(s for s, _ in self.obs) / n
        my = sum(t for _, t in self.obs) / n
        var = sum((s - mx) ** 2 for s, _ in self.obs)
        b = sum((s - mx) * (t - my) for s, t in self.obs) / var if var else 0.0
        return max(0.0, my + b * (size - mx))


class Eager:
    name = "eager"

    def due(self, now, queue, ctx):
        return bool(queue)


class Periodic:
    def __init__(self, days):
        self.days = days
        self.name = f"periodic-{days}d"
        self.last = None

    def due(self, now, queue, ctx):
        if self.last is None:
            self.last = now
        if queue and now - self.last >= timedelta(days=self.days):
            self.last = now
            return True
        return False


class DeadlineAware:
    def __init__(self, margin_days=2.0, max_exposure_days=None, max_batch=None,
                 max_dead_frac=None):
        self.margin = timedelta(days=margin_days)
        self.max_exposure = timedelta(days=max_exposure_days) if max_exposure_days else None
        self.max_batch, self.max_dead_frac = max_batch, max_dead_frac
        self.name = "deadline-aware" + (f"-exp{max_exposure_days}d" if max_exposure_days else "")

    def due(self, now, queue, ctx):
        if not queue:
            return False
        est = timedelta(seconds=ctx["est_purge_seconds"] * ctx.get("time_scale", 1.0))
        slack = min(to_utc(r["deadline"]) for r in queue) - now - est
        if slack <= self.margin:
            return True
        if self.max_exposure and now - min(to_utc(r["logical_at"]) for r in queue) >= self.max_exposure:
            return True
        if self.max_batch and len(queue) >= self.max_batch:
            return True
        if self.max_dead_frac and ctx["dead_frac"] >= self.max_dead_frac:
            return True
        return False


class PurgeScheduler:
    def __init__(self, engine, policy, time_scale=1.0):
        """time_scale converts measured purge seconds into the scheduler's time, so a
        small test store can stand in for a large one (1.0 = real time)."""
        self.engine, self.policy, self.time_scale = engine, policy, time_scale
        self.cost = CostModel()
        self.batches = []

    def _size(self):
        rel, vecs = self.engine.rel, self.engine.vecs
        rows = rel.query("SELECT (SELECT COUNT(*) FROM patient_record) + "
                         "(SELECT COUNT(*) FROM data_subject) AS n")[0]["n"]
        return rows + vecs.stats()["stored"]

    def tick(self, now):
        queue = self.engine.pending_purge()
        st = self.engine.vecs.stats()
        size = self._size()
        ctx = {"est_purge_seconds": self.cost.predict(size), "time_scale": self.time_scale,
               "dead_frac": st["tombstoned"] / st["stored"] if st["stored"] else 0.0}
        if not self.policy.due(now, queue, ctx):
            return None
        res = self.engine.purge([r["request_id"] for r in queue], policy=self.policy.name)
        if res and res.get("blocked"):       # an open transaction elsewhere: retry next tick
            self.blocked_ticks = getattr(self, "blocked_ticks", 0) + 1
            return res
        if res:
            self.cost.add(size, res["seconds"])
            self.batches.append({"at": now, "n": len(queue), "seconds": res["seconds"]})
        return res
