"""Evaluation E (real stack only): does the erased data survive in the write-ahead log or in
MongoDB's storage files, after the full engine (VACUUM FULL, compact) has certified it?

For a fresh store of 100 patients, 10 subjects are erased with the proposed engine. Then
PostgreSQL is checkpointed and MongoDB fsync'ed, and the raw bytes are searched for each
subject's name:
  WAL          the PostgreSQL WAL written since the store was created (LSN-bounded, so
               older runs with the same names are not counted)
  Mongo files  the WiredTiger files of this database's collections and indexes, read
               before erasure (control: shows the probe can see names) and after
Run with MongoDB's default block compression (snappy) and with compression off.
Every run gives the patients unique surnames (a random token), so the search can cover ALL
WAL files, including segments recycled for reuse, and MongoDB's journal, without matching
older runs that used the same names.

Needs the Docker containers (names via PG_CONTAINER / MONGO_CONTAINER).
Run:  PG_DSN=... MONGO_URI=... PGVECTOR_DSN=... python eval/eval_e_logs_files.py
"""
import os
import random
import string
import subprocess

import psycopg2

from common import save, table

from erasure.engine import ErasureEngine
import erasure.world as world
from erasure.world import make_world

PGC = os.getenv("PG_CONTAINER", "erasure-pg16")
MGC = os.getenv("MONGO_CONTAINER", "erasure-mongo7")
N, K = 100, 10


def sh(container, cmd):
    return subprocess.run(["docker", "exec", container, "sh", "-c", cmd], capture_output=True,
                          check=True).stdout


def wal_bytes(c, start, end):
    cur = c.cursor()
    cur.execute("SELECT file_name, file_offset FROM pg_walfile_name_offset(%s)", (start,))
    f0, o0 = cur.fetchone()
    cur.execute("SELECT file_name, file_offset FROM pg_walfile_name_offset(%s)", (end,))
    f1, o1 = cur.fetchone()
    files = sorted(x for x in sh(PGC, 'ls "$PGDATA/pg_wal"').decode().split() if len(x) == 24 and f0 <= x <= f1)
    out = b""
    for f in files:
        data = sh(PGC, f'cat "$PGDATA/pg_wal/{f}"')
        lo = o0 if f == f0 else 0
        hi = o1 if f == f1 else len(data)
        out += data[lo:hi]
    return out


def all_wal():
    return sh(PGC, 'cat "$PGDATA"/pg_wal/0*')


def mongo_journal():
    return sh(MGC, "cat /data/db/journal/WiredTigerLog.* 2>/dev/null || true")


def mongo_files(db):
    names = set()
    for col in db.list_collection_names():
        stats = db.command("collStats", col)
        names.add(stats["wiredTiger"]["uri"].split("table:")[1] + ".wt")
        for d in stats.get("indexDetails", {}).values():
            names.add(d["uri"].split("table:")[1] + ".wt")
    return b"".join(sh(MGC, f"cat /data/db/{n}") for n in sorted(names))


def run(compressor):
    if compressor == "snappy (default)":
        os.environ.pop("MONGO_BLOCK_COMPRESSOR", None)
    else:
        os.environ["MONGO_BLOCK_COMPRESSOR"] = compressor
    c = psycopg2.connect(os.environ["PG_DSN"])
    c.autocommit = True
    cur = c.cursor()
    cur.execute("SELECT pg_current_wal_lsn()")
    start = cur.fetchone()[0]
    token = "".join(random.choice(string.ascii_uppercase) for _ in range(6))
    base = list(world.LAST)
    world.LAST = [l + token for l in base]          # unique surnames for this run only
    try:
        w = make_world(n_patients=N, seed=21)
    finally:
        world.LAST = base
    targets = random.Random(21).sample(w.subjects, K)
    names = {s: w.rel.query("SELECT name FROM data_subject WHERE subject_id = ?", (s,))[0]["name"]
             for s in targets}
    w.docs.client.admin.command("fsync")
    before = mongo_files(w.docs.db)
    eng = ErasureEngine(w.rel, w.docs, w.vecs)
    certified = sum(bool(eng.execute(eng.submit(s))["proof"]) for s in targets)
    cur.execute("CHECKPOINT")
    w.docs.client.admin.command("fsync")
    cur.execute("SELECT pg_current_wal_lsn()")
    end = cur.fetchone()[0]
    wal = wal_bytes(c, start, end)
    after = mongo_files(w.docs.db)
    wal_all = all_wal()
    journal = mongo_journal()
    cur.execute("SELECT current_setting('max_wal_size'), current_setting('wal_keep_size'), "
                "current_setting('wal_compression')")
    mws, wks, wc = cur.fetchone()
    c.close()
    enc = {s: n.encode() for s, n in names.items()}
    return {"mongo_compression": compressor, "subjects": K, "certified": certified,
            "name_in_WAL_since_start_%": 100.0 * sum(e in wal for e in enc.values()) / K,
            "name_in_any_WAL_file_%": 100.0 * sum(e in wal_all for e in enc.values()) / K,
            "WAL_MB_all_files": round(len(wal_all) / 2**20),
            "name_in_mongo_files_before_%": 100.0 * sum(e in before for e in enc.values()) / K,
            "name_in_mongo_files_after_%": 100.0 * sum(e in after for e in enc.values()) / K,
            "name_in_mongo_journal_%": 100.0 * sum(e in journal for e in enc.values()) / K,
            "max_wal_size": mws, "wal_keep_size": wks, "wal_compression": wc}


def main():
    assert os.getenv("PG_DSN") and os.getenv("MONGO_URI"), "real stack only"
    rows = [run("snappy (default)"), run("none")]
    os.environ.pop("MONGO_BLOCK_COMPRESSOR", None)
    table(rows)
    print("\nsaved", save("e_logs_files", rows))


if __name__ == "__main__":
    main()
