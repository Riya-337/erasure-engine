"""Part 1 of the system: lineage capture.

Every source record and every derived artifact is registered as a DATA_ITEM, and each
derivation is recorded as a LINEAGE_EDGE (parent -> child).
"""
from datetime import datetime, timezone


def now():
    return datetime.now(timezone.utc).isoformat()


def to_utc(x):
    """Timestamps come back as str from SQLite but datetime from PostgreSQL."""
    if isinstance(x, str):
        x = datetime.fromisoformat(x)
    return x.astimezone(timezone.utc)


def to_utc_iso(x):
    return to_utc(x).isoformat()


def register_item(rel, store_id, kind, store_ref, subject_id=None, parents=()):
    """Register an item and the edges from each parent item to it. Returns item_id."""
    item_id = rel.insert(
        "INSERT INTO data_item (subject_id, store_id, kind, store_ref) "
        "VALUES (?, ?, ?, ?) RETURNING item_id",
        (subject_id, store_id, kind, store_ref))
    for p in parents:
        rel.execute("INSERT INTO lineage_edge (parent_item_id, child_item_id, created_at) "
                    "VALUES (?, ?, ?)", (p, item_id, now()))
    return item_id


def closure_for_subject(rel, subject_id):
    """All items that must be erased for a subject: the items they own plus every
    descendant reachable through lineage edges (recursive CTE, works on PG and SQLite).
    Derived items come first so children are removed before their parents."""
    return rel.query(
        """
        WITH RECURSIVE tgt(item_id) AS (
            SELECT item_id FROM data_item WHERE subject_id = ?
            UNION
            SELECT e.child_item_id
              FROM lineage_edge e JOIN tgt t ON e.parent_item_id = t.item_id
        )
        SELECT d.item_id, d.subject_id, d.kind, d.store_ref,
               s.store_type, s.delete_mode
          FROM data_item d
          JOIN tgt ON tgt.item_id = d.item_id
          JOIN store s ON s.store_id = d.store_id
         ORDER BY d.kind DESC, d.item_id DESC
        """, (subject_id,))
