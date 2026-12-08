"""Contribution A: physical residue below the query layer.

A DELETE or UPDATE removes a row from every query result, but the database engine
does not overwrite its bytes:

  * SQLite moves the cell to a freeblock or the page to the freelist; the old bytes stay
    in the file until the space is reused or VACUUM runs. PRAGMA secure_delete zeroes
    the bytes a DELETE frees, but NOT the stale copies that earlier B-tree page splits
    left behind (measured in eval/eval_a_physical.py), so VACUUM is still required.
  * PostgreSQL (MVCC) keeps the old tuple version as a dead tuple in the heap page until
    VACUUM. A lazy VACUUM compacts each page by sliding the live tuples over the dead
    ones, which overwrites most dead bytes, but NOT a dead tuple at the edge of the free
    space (e.g. the most recently inserted tuple on its page): its bytes stay in the
    page's free gap. Verified on PostgreSQL 16.15 for heap tuples; VACUUM FULL (a full
    table rewrite) removed them in every case, so it is the engine's default.
    The write-ahead log and base backups are out of scope (see README, Limitations).

The probe reads the storage pages directly (SQLite: the serialized database image;
PostgreSQL: pageinspect's get_raw_page for every heap, TOAST and index relation in the
schema) and searches for the subject's identifying strings byte for byte.
"""
import time

PAGE_SIZE_PG = 8192


def _positions(buf, pat):
    out, i = [], buf.find(pat)
    while i >= 0:
        out.append(i)
        i = buf.find(pat, i + 1)
    return out


def _residue(buf, needle, supers):
    """Offsets where `needle` occurs in `buf` and is NOT part of a longer live value.
    Records are packed with no separators (SQLite stores 'Arjun GuptaIN-DPDP'), so word
    boundaries cannot be used; instead an occurrence inside a live superstring such as
    'Nisha Nair' (for the needle 'Isha Nair') is discounted."""
    hits = set(_positions(buf, needle))
    for sup in supers:
        k = sup.find(needle)
        while k >= 0:
            hits -= {p + k for p in _positions(buf, sup)}
            k = sup.find(needle, k + 1)
    return sorted(hits)


def _live_supers(rel, needles):
    vals = {r["v"] for r in rel.query("SELECT name AS v FROM data_subject "
                                      "UNION SELECT full_name FROM patient_record")}
    return {n: [v.encode("utf-8") for v in vals if n in v and v != n] for n in needles}


def _pg_relations(rel):
    rows = rel.query("""
        SELECT c.oid::regclass::text AS name, c.relkind, pg_relation_size(c.oid) AS bytes
          FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'public' AND c.relkind IN ('r', 'i', 'm')
        UNION ALL
        SELECT t.oid::regclass::text, t.relkind, pg_relation_size(t.oid)
          FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
          JOIN pg_class t ON t.oid = c.reltoastrelid
         WHERE n.nspname = 'public'""")
    return rows


def ensure_pageinspect(rel):
    if rel.kind == "postgres":                                          # needs superuser
        from .db import ensure_extension
        rel.commit()
        ensure_extension(rel.conn.cursor(), "pageinspect")
        rel.commit()


def scan(rel, needles):
    """Search the relational store's physical pages. Returns
    {needle: [location, ...]} where a location is 'page N' (SQLite) or 'relation:block'."""
    needles = [n for n in needles if n]
    supers = _live_supers(rel, needles)
    pats = {n: (n.encode("utf-8"), supers[n]) for n in needles}
    hits = {n: [] for n in needles}
    if rel.kind == "sqlite":
        img = rel.raw_bytes()
        psize = rel.query("PRAGMA page_size")[0]["page_size"]
        for n, (pat, sup) in pats.items():
            hits[n] = sorted({f"page {o // psize + 1}" for o in _residue(img, pat, sup)})
        return hits
    ensure_pageinspect(rel)
    rel.commit()
    for r in _pg_relations(rel):
        n_pages = int(r["bytes"]) // PAGE_SIZE_PG
        if not n_pages:
            continue
        pages = rel.query("SELECT b, get_raw_page(?, b::int) AS p "
                          "FROM generate_series(0, ?) AS b", (r["name"], n_pages - 1))
        for row in pages:
            blk, page = row["b"], row["p"]
            for n, (pat, sup) in pats.items():
                if _residue(page, pat, sup):
                    hits[n].append(f"{r['name']}:{blk}")
    return hits


def horizon_blockers(rel, wait_s=5.0):
    """PostgreSQL: other sessions in this database that hold a transaction id or a
    snapshot. While any exists, VACUUM (even VACUUM FULL) must keep dead tuples that the
    session might still see, so erased rows and vectors survive the purge. Conservative:
    any open transaction counts. (Prepared transactions and replication slots can also
    hold the horizon; not checked here.)"""
    if rel.kind != "postgres":
        return []
    deadline = time.perf_counter() + wait_s
    while True:      # short-lived snapshots (e.g. an autovacuum worker) clear by themselves
        rows = rel.query("""
            SELECT pid, backend_type, state, xact_start::text AS xact_start,
                   left(query, 80) AS query
              FROM pg_stat_activity
             WHERE datname = current_database() AND pid <> pg_backend_pid()
               AND (backend_xid IS NOT NULL OR backend_xmin IS NOT NULL)""")
        rel.commit()                   # do not hold a snapshot ourselves
        if not rows or time.perf_counter() >= deadline:
            return rows
        time.sleep(0.2)


def sanitize(rel, mode="full"):
    """Physically purge dead row versions from the relational store. Returns seconds.

    mode 'full'  : SQLite VACUUM (rewrites the whole file) / PostgreSQL VACUUM FULL
    mode 'lazy'  : PostgreSQL plain VACUUM (frees space, does not zero it); on SQLite
                   the same as 'full' because SQLite has no lazy vacuum
    mode 'none'  : nothing (logical erasure only)
    """
    t0 = time.perf_counter()
    if mode == "none":
        pass
    elif rel.kind == "sqlite":
        rel.maintenance("VACUUM")
    else:
        rel.maintenance("VACUUM FULL" if mode == "full" else "VACUUM")
    return time.perf_counter() - t0


def secure_delete(rel, on=True):
    """SQLite only: zero freed bytes at DELETE/UPDATE time (no PostgreSQL equivalent).
    Returns the previous setting so callers can restore it."""
    if rel.kind != "sqlite":
        return False
    prev = bool(rel.query("PRAGMA secure_delete")[0]["secure_delete"])
    rel.conn.execute(f"PRAGMA secure_delete = {'ON' if on else 'OFF'}")
    return prev
