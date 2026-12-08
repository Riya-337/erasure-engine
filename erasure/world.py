"""Builds a fresh synthetic hospital dataset across all three stores and registers
lineage as the data is ingested (this is the 'RAG ingestion pipeline' of the demo)."""
import random

from .db import RelDB
from .docstore import make_docstore
from .embedder import DIM, embed
from .lineage import register_item
from .vectorstore import make_vectorstore

FIRST = ["Aarav", "Diya", "Rohan", "Ananya", "Vikram", "Meera", "Kabir", "Isha", "Arjun", "Nisha"]
LAST = ["Sharma", "Iyer", "Reddy", "Nair", "Gupta", "Menon", "Rao", "Kulkarni", "Patel", "Das"]
DEPTS = ["Cardiology", "Neurology", "Oncology", "Orthopaedics", "Endocrinology"]
DX = {"Cardiology": "hypertension", "Neurology": "migraine", "Oncology": "anaemia",
      "Orthopaedics": "knee osteoarthritis", "Endocrinology": "type 2 diabetes"}

STORE_PG, STORE_MONGO, STORE_VEC = 1, 2, 3


class World:
    def __init__(self, rel, docs, vecs, subjects):
        self.rel, self.docs, self.vecs, self.subjects = rel, docs, vecs, subjects


def make_world(n_patients=30, seed=7, dataset=None, local=False):
    """dataset=None builds the synthetic hospital. Passing a list from datasets.load_mtsamples()
    uses those real notes instead (each note is used for exactly one patient).
    local=True always uses the in-memory stores, even when PG_DSN / MONGO_URI /
    PGVECTOR_DSN are set (a private copy that does not reset the shared databases)."""
    rng = random.Random(seed)
    rel = RelDB(local=local)
    rel.init_schema(reset=True)
    docs, vecs = make_docstore(local), make_vectorstore(DIM, local)
    for sid, st, mode in [(STORE_PG, "postgres", "hard"), (STORE_MONGO, "mongo", "hard"),
                          (STORE_VEC, "vector", "hard")]:
        rel.execute("INSERT INTO store (store_id, store_type, delete_mode) VALUES (?, ?, ?)",
                    (sid, st, mode))

    names = [f"{f} {l}" for f in FIRST for l in LAST]
    rng.shuffle(names)
    if n_patients > len(names):                       # larger worlds for the evaluation:
        extra = [f"{f} {m}. {l}" for m in "ABCDEFGHJKLMNPRSTVW" for f in FIRST for l in LAST]
        random.Random(seed + 1).shuffle(extra)        # unique names, first 100 unchanged
        names += extra
    subjects, note_items = [], {}
    pool = list(range(len(dataset or [])))            # real notes not yet given to a patient
    rng.shuffle(pool)
    n_patients = min(n_patients, len(names))

    for i in range(n_patients):
        name, age = names[i], rng.randint(25, 80)
        n_notes = rng.choice([1, 2, 2, 3, 4])             # patients differ: 1 to 4 notes
        if dataset is not None:
            if not pool:
                break                                     # all real notes are used up
            picked = [dataset[pool.pop()] for _ in range(min(n_notes, len(pool)))]
            n_notes = len(picked)
            dept = picked[0]["specialty"]
            dx = (picked[0]["summary"] or picked[0]["title"] or dept)[:100]
        else:
            dept = DEPTS[i % len(DEPTS)]
            dx = DX[dept]
        sid = rel.insert("INSERT INTO data_subject (name, jurisdiction) VALUES (?, ?) "
                         "RETURNING subject_id", (name, "IN-DPDP" if i % 3 else "EU-GDPR"))
        subjects.append(sid)

        # relational source row
        rec = rel.insert("INSERT INTO patient_record (subject_id, full_name, dob, diagnosis) "
                         "VALUES (?, ?, ?, ?) RETURNING record_id",
                         (sid, name, f"{2026 - age}-01-01", dx))
        register_item(rel, STORE_PG, "source", f"patient_record:{rec}", subject_id=sid)

        # two clinical notes (MongoDB) -> each gets an embedding and a cached answer
        for k in range(n_notes):
            if dataset is not None:
                text = picked[k]["text"]                  # real clinical note, unchanged
            else:
                text = (f"{name}, age {age}, {dept} visit {k + 1}. Diagnosis: {dx}. "
                        f"Plan: review medication, follow up in {rng.randint(2, 8)} weeks.")
            doc_id = docs.insert("clinical_notes", {"text": text})
            note = register_item(rel, STORE_MONGO, "source", f"clinical_notes:{doc_id}",
                                 subject_id=sid)
            note_items.setdefault(sid, []).append(note)

            vid = vecs.add(embed(text))                       # derived: embedding
            register_item(rel, STORE_VEC, "derived", f"vec:{vid}", parents=[note])

            for _ in range(rng.choice([0, 1, 1, 2])):        # 0 to 2 cached chatbot answers
                cache = docs.insert("answer_cache", {        # derived: cached RAG answer
                    "text": f"Q: what is {name}'s diagnosis? A: {dx} ({dept})."})
                register_item(rel, STORE_MONGO, "derived", f"answer_cache:{cache}",
                              parents=[note])

    # derived: department summaries built from several patients' notes (shared artifact)
    d = 0
    while d < len(subjects) - 1:
        group = subjects[d:d + rng.choice([2, 3, 4])]    # summaries cover 2 to 4 patients
        d += len(group)
        if len(group) < 2 or rng.random() < 0.35:        # some patients are in no summary
            continue
        who = ", ".join(rel.query("SELECT name FROM data_subject WHERE subject_id = ?",
                                  (s,))[0]["name"] for s in group)
        sid_ = docs.insert("dept_summary", {"text": f"Weekly summary: patients {who} reviewed."})
        register_item(rel, STORE_MONGO, "derived", f"dept_summary:{sid_}",
                      parents=[note_items[s][0] for s in group])

    rel.commit()
    return World(rel, docs, vecs, subjects)
