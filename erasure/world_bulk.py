"""Bulk loader for large synthetic hospitals (10,000 to 100,000+ patients) on the real stack.

Builds the same kind of data as world.make_world (patient row, 1-4 clinical notes, one
embedding per note, 0-2 cached answers per note, shared department summaries, and the
lineage of all of it), but loads it in bulk: PostgreSQL COPY, MongoDB insert_many with
client-side ObjectIds, and pgvector COPY followed by one HNSW index build. Row-by-row
loading would take hours at this size.

Patient names are unique: first name, two middle initials and last name drawn from larger
lists (30 x 19 x 19 x 30 = 324,900 combinations).

Requires PG_DSN, MONGO_URI and PGVECTOR_DSN (PostgreSQL + MongoDB + pgvector).
"""
import io
import random
import time
from datetime import datetime, timezone

from bson import ObjectId

from .db import RelDB
from .docstore import make_docstore
from .embedder import DIM, embed_many
from .vectorstore import make_vectorstore
from .world import DEPTS, DX, STORE_MONGO, STORE_PG, STORE_VEC, World

FIRST = ["Aarav", "Diya", "Rohan", "Ananya", "Vikram", "Meera", "Kabir", "Isha", "Arjun", "Nisha",
         "Aditya", "Kavya", "Siddharth", "Pooja", "Rahul", "Sneha", "Karan", "Riya", "Varun", "Tanvi",
         "Nikhil", "Shreya", "Aman", "Neha", "Yash", "Priya", "Dev", "Anjali", "Harsh", "Kiara"]
LAST = ["Sharma", "Iyer", "Reddy", "Nair", "Gupta", "Menon", "Rao", "Kulkarni", "Patel", "Das",
        "Verma", "Joshi", "Mehta", "Bose", "Pillai", "Chopra", "Malhotra", "Banerjee", "Shetty", "Desai",
        "Kapoor", "Saxena", "Bhat", "Hegde", "Naidu", "Mishra", "Thakur", "Agarwal", "Sinha", "Kamath"]
MID = "ABCDEFGHJKLMNPRSTVW"


def _names(n, seed):
    rng = random.Random(seed)
    pool = [(f, a, b, l) for f in FIRST for a in MID for b in MID for l in LAST]
    if n > len(pool):
        raise ValueError(f"at most {len(pool)} unique names")
    return [f"{f} {a}. {b}. {l}" for f, a, b, l in rng.sample(pool, n)]


def _copy(cur, table, cols, rows):
    buf = io.StringIO()
    for r in rows:
        buf.write("\t".join("\\N" if v is None else str(v).replace("\\", "\\\\").replace("\t", " ")
                            .replace("\n", " ") for v in r) + "\n")
    buf.seek(0)
    cur.copy_expert(f"COPY {table} ({', '.join(cols)}) FROM STDIN", buf)


def make_world_bulk(n_patients, seed=7, log=print):
    t0 = time.perf_counter()
    rng = random.Random(seed)
    rel = RelDB()
    assert rel.kind == "postgres", "bulk loader needs PG_DSN"
    rel.init_schema(reset=True)
    docs, vecs = make_docstore(), make_vectorstore(DIM)
    assert docs.kind == "mongodb" and vecs.kind == "pgvector", "bulk loader needs MONGO_URI and PGVECTOR_DSN"
    now = datetime.now(timezone.utc).isoformat()

    subj, recs, items, edges = [], [], [], []
    mongo = {"clinical_notes": [], "answer_cache": [], "dept_summary": []}
    note_texts, vec_items = [], []           # embeddings computed in one batch afterwards
    first_note = {}
    item_id = vid = rec_id = 0
    names = _names(n_patients, seed)

    def item(subject, store, kind, ref, parents=()):
        nonlocal item_id
        item_id += 1
        items.append((item_id, subject, store, kind, ref))
        for p_ in parents:
            edges.append((p_, item_id, now))
        return item_id

    for i in range(n_patients):
        sid, name, age = i + 1, names[i], rng.randint(25, 80)
        dept = DEPTS[i % len(DEPTS)]
        dx = DX[dept]
        subj.append((sid, name, "IN-DPDP" if i % 3 else "EU-GDPR"))
        rec_id += 1
        recs.append((rec_id, sid, name, f"{2026 - age}-01-01", dx))
        item(sid, STORE_PG, "source", f"patient_record:{rec_id}")
        for k in range(rng.choice([1, 2, 2, 3, 4])):
            text = (f"{name}, age {age}, {dept} visit {k + 1}. Diagnosis: {dx}. "
                    f"Plan: review medication, follow up in {rng.randint(2, 8)} weeks.")
            oid = ObjectId()
            mongo["clinical_notes"].append({"_id": oid, "text": text})
            note = item(sid, STORE_MONGO, "source", f"clinical_notes:{oid}")
            first_note.setdefault(sid, note)
            vid += 1
            note_texts.append(text)
            vec_items.append(vid)
            item(None, STORE_VEC, "derived", f"vec:{vid}", parents=[note])
            for _ in range(rng.choice([0, 1, 1, 2])):
                cid = ObjectId()
                mongo["answer_cache"].append({"_id": cid, "text": f"Q: what is {name}'s diagnosis? A: {dx} ({dept})."})
                item(None, STORE_MONGO, "derived", f"answer_cache:{cid}", parents=[note])
    d = 0
    while d < n_patients - 1:
        group = list(range(d + 1, min(n_patients, d + rng.choice([2, 3, 4])) + 1))
        d += len(group)
        if len(group) < 2 or rng.random() < 0.35:
            continue
        oid = ObjectId()
        who = ", ".join(names[s - 1] for s in group)
        mongo["dept_summary"].append({"_id": oid, "text": f"Weekly summary: patients {who} reviewed."})
        item(None, STORE_MONGO, "derived", f"dept_summary:{oid}", parents=[first_note[s] for s in group])
    t_gen = time.perf_counter()

    cur = rel.conn.cursor()
    cur.execute("INSERT INTO store (store_id, store_type, delete_mode) VALUES "
                f"({STORE_PG}, 'postgres', 'hard'), ({STORE_MONGO}, 'mongo', 'hard'), ({STORE_VEC}, 'vector', 'hard')")
    _copy(cur, "data_subject", ["subject_id", "name", "jurisdiction"], subj)
    _copy(cur, "patient_record", ["record_id", "subject_id", "full_name", "dob", "diagnosis"], recs)
    _copy(cur, "data_item", ["item_id", "subject_id", "store_id", "kind", "store_ref"], items)
    _copy(cur, "lineage_edge", ["parent_item_id", "child_item_id", "created_at"], edges)
    for t, c in (("data_subject", "subject_id"), ("patient_record", "record_id"), ("data_item", "item_id")):
        cur.execute(f"SELECT setval(pg_get_serial_sequence('{t}', '{c}'), (SELECT MAX({c}) FROM {t}))")
    rel.commit()
    t_pg = time.perf_counter()

    for col, rows in mongo.items():
        for j in range(0, len(rows), 20000):
            docs.db[col].insert_many(rows[j:j + 20000], ordered=False)
    t_mongo = time.perf_counter()

    emb = embed_many(note_texts)
    t_emb = time.perf_counter()
    vecs.bulk_load(vec_items, emb)
    t_vec = time.perf_counter()
    rel.maintenance("ANALYZE")
    log(f"  {n_patients} patients: {len(items)} items, {len(edges)} edges, "
        f"{sum(len(r) for r in mongo.values())} documents, {len(vec_items)} vectors | generate "
        f"{t_gen - t0:.0f} s, PostgreSQL {t_pg - t_gen:.0f} s, MongoDB {t_mongo - t_pg:.0f} s, "
        f"embed {t_emb - t_mongo:.0f} s, pgvector+HNSW {t_vec - t_emb:.0f} s")
    w = World(rel, docs, vecs, list(range(1, n_patients + 1)))
    w.stats = {"items": len(items), "edges": len(edges), "documents": sum(len(r) for r in mongo.values()),
               "vectors": len(vec_items), "load_s": t_vec - t0, "embed_s": t_emb - t_mongo}
    return w
