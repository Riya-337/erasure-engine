"""Shared helpers for the evaluation scripts (run them from the project root:
python eval/eval_a_physical.py, and so on). Results go to results/<name>.csv."""
import csv
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
RESULTS = ROOT / "results"


def save(name, rows):
    RESULTS.mkdir(exist_ok=True)
    if "--quick" in sys.argv:            # never overwrite the full-size results
        name += "_quick"
    # label results by the real backends in use (no suffix = SQLite + in-memory stand-ins)
    for env, tag in (("PG_DSN", "_pg"), ("MONGO_URI", "_mongo"), ("PGVECTOR_DSN", "_pgvector")):
        if os.getenv(env):
            name += tag
    path = RESULTS / f"{name}.csv"
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return path


def table(rows, cols=None):
    """Print rows as a Markdown table (paste straight into the paper draft)."""
    cols = cols or list(rows[0].keys())
    fmt = lambda v: f"{v:.3g}" if isinstance(v, float) else str(v)
    cells = [[fmt(r[c]) for c in cols] for r in rows]
    width = [max(len(c), *(len(x[i]) for x in cells)) for i, c in enumerate(cols)]
    print("| " + " | ".join(c.ljust(w) for c, w in zip(cols, width)) + " |")
    print("|" + "|".join("-" * (w + 2) for w in width) + "|")
    for x in cells:
        print("| " + " | ".join(v.ljust(w) for v, w in zip(x, width)) + " |")
