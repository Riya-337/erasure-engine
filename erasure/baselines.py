"""The two baselines the proposed engine is compared against."""
from .lineage import closure_for_subject


def naive_delete(rel, docs, vecs, subject_id):
    """Plain relational DELETE: only the PostgreSQL row goes."""
    rel.execute("DELETE FROM patient_record WHERE subject_id = ?", (subject_id,))
    rel.commit()


def soft_delete(rel, docs, vecs, subject_id):
    """What an app team typically does without lineage: delete the source row and the
    source documents it knows about, and call the vector DB's delete(ids) API, which
    only tombstones. Derived caches and summaries are unknown to it, so they stay."""
    for it in closure_for_subject(rel, subject_id):
        a, b = it["store_ref"].split(":", 1)
        if it["store_type"] == "postgres":
            rel.execute("DELETE FROM patient_record WHERE record_id = ?", (int(b),))
        elif it["store_type"] == "mongo" and it["kind"] == "source":
            docs.delete(a, b)
        elif it["store_type"] == "vector":
            vecs.soft_delete([int(b)])
    rel.commit()
