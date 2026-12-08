"""Repeated runs: each experiment with several random seeds (different patients, names,
note counts, request arrival times), reported as mean, standard deviation, min and max.

  A  physical residue        5 seeds x 3 store sizes   (SQLite; real stack: see note)
  B  purge scheduling        5 seeds, full size         (1,500 patients, 120 days)
  D  stronger baselines      5 seeds x 30 patients
  C  crash recovery is exhaustive (every crash point), so it is not repeated.

Run:  python eval/eval_repeats.py [--seeds 5] [--only A,B,D]
On the real stack (PG_DSN etc. set) use fewer seeds: each D seed takes about 5 minutes.
"""
import statistics as st
import sys

from common import save, table

import eval_a_physical as A
import eval_b_scheduling as B
import eval_d_baselines as D


def arg(name, default):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


SEEDS = int(arg("--seeds", 5))
ONLY = arg("--only", "A,B,D").split(",")


def summ(vals):
    return {"mean": st.mean(vals), "sd": st.pstdev(vals), "min": min(vals), "max": max(vals)}


def agg(rows, keys, metrics):
    out = []
    for k in sorted({tuple(r[x] for x in keys) for r in rows}, key=str):
        grp = [r for r in rows if tuple(r[x] for x in keys) == k]
        row = dict(zip(keys, k))
        row["runs"] = len(grp)
        for m in metrics:
            s = summ([float(r[m]) for r in grp])
            row[f"{m}_mean"], row[f"{m}_sd"], row[f"{m}_min"], row[f"{m}_max"] = s["mean"], s["sd"], s["min"], s["max"]
        out.append(row)
    return out


def main():
    if "A" in ONLY:
        raw = [dict(A.run(n, s, seed=11 + i), seed=11 + i)
               for i in range(SEEDS) for n in A.SIZES for s in A.STRATEGIES]
        rows = agg(raw, ["subjects", "strategy"], ["name_in_pages_%", "ghost_vectors_%", "purge_ms_per_request"])
        print("=== A repeated"); table(rows, ["subjects", "strategy", "runs", "name_in_pages_%_mean",
                                              "name_in_pages_%_sd", "ghost_vectors_%_mean", "purge_ms_per_request_mean"])
        print("saved", save("repeat_a", rows), save("repeat_a_runs", raw))
    if "B" in ONLY:
        raw = [dict(B.simulate(p, seed=5 + i), seed=5 + i) for i in range(SEEDS) for p in B.policies()]
        rows = agg(raw, ["policy"], ["purges", "purge_s", "misses", "exposure_mean_d", "exposure_max_d"])
        print("=== B repeated"); table(rows, ["policy", "runs", "purges_mean", "purge_s_mean", "purge_s_sd",
                                              "misses_mean", "misses_max", "exposure_mean_d_mean"])
        print("saved", save("repeat_b", rows), save("repeat_b_runs", raw))
    if "D" in ONLY:
        raw = []
        for i in range(SEEDS):
            per = [D.one(j, s, seed=7 + i) for s in D.STRATEGIES for j in range(D.N_SUBJECTS)]
            for s in D.STRATEGIES:
                rs = [r for r in per if r["strategy"] == s]
                raw.append({"seed": 7 + i, "strategy": s,
                            "RL_%": 100.0 * sum(r["leaked"] for r in rs) / sum(r["items"] for r in rs),
                            "name_in_pages_%": 100.0 * sum(r["name_in_pages"] for r in rs) / len(rs),
                            "ms": st.mean(r["ms"] for r in rs)})
            print(f"D seed {7 + i} done", flush=True)
        rows = agg(raw, ["strategy"], ["RL_%", "name_in_pages_%", "ms"])
        print("=== D repeated"); table(rows, ["strategy", "runs", "RL_%_mean", "RL_%_sd", "RL_%_min", "RL_%_max",
                                              "name_in_pages_%_mean", "name_in_pages_%_sd", "ms_mean"])
        print("saved", save("repeat_d", rows), save("repeat_d_runs", raw))


if __name__ == "__main__":
    main()
