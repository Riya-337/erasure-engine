# Verifiable Right-to-Erasure Engine

**When a person asks to be forgotten, is their data really gone?**

**Live demo: [erasure-engine.onrender.com](https://erasure-engine.onrender.com)** (free hosting: the first visit
after a quiet spell takes about a minute to wake up). The online demo uses SQLite and in-memory stand-ins
for the three databases; the results below come from the real servers.

A chatbot built on retrieval-augmented generation (RAG) keeps one patient's data in many places: a
row in PostgreSQL, clinical notes in MongoDB, embedding vectors in a vector index, cached answers and
summaries. India's DPDP Act, 2023 and GDPR Article 17 give every person the right to have all of it
erased. A plain SQL `DELETE` removes only the row, and even a "deleted" row or vector stays readable
in the database's raw storage pages until a physical purge.

This engine finds every copy of a person's data across PostgreSQL, MongoDB and a pgvector (HNSW)
index, deletes all of it, checks the raw storage pages to prove nothing is left, and only then issues
a tamper-evident erasure certificate.

## Results (PostgreSQL 16, pgvector, MongoDB 7)

| What was measured | Result |
|---|---|
| Items still recoverable after deleting every copy but skipping the physical purge | **26.4%** |
| Items still recoverable with the full engine | **0%** |
| Purge cost with deadline-aware batching vs purging each request separately | **19× cheaper** (11 s vs 206 s), no missed deadline |
| Crash recovery: injected crash points after which the erasure still finished and was certified | **111 / 111** |
| Largest test | **100,000 patients** (842,944 stored items), every request certified, lineage query about 30 ms |

Also measured: a single open transaction silently stops `VACUUM FULL` from removing deleted rows
(the engine detects this and waits), and MongoDB's journal and PostgreSQL's WAL still hold erased
data after certification, which is reported as a remaining risk. All numbers come from the scripts
in `eval/` and the CSV files in `results/`; see [docs/DETAILS.md](docs/DETAILS.md).

## How it works

1. **Lineage.** Every stored item and everything derived from it (embeddings, cached answers,
   summaries) is recorded at ingestion in a normalised (BCNF) PostgreSQL schema. One recursive SQL
   query returns all copies of a person's data.
2. **Two-phase erasure.** A logical delete in all three stores makes the data unreachable at once.
   A physical purge (`VACUUM FULL`, index rebuild) later removes the bytes, batched so that every
   legal deadline is still met.
3. **Verification.** Identifier lookups, retrieval probes and raw-page scans confirm that nothing is
   left, including "ghost" vectors inside the HNSW index.
4. **Certificate.** Only when every check is clean does the engine issue a hash-chained SHA-256
   certificate. Editing any earlier record breaks the chain.
5. **Crash safety.** The deletion plan is written to an intent log before anything is deleted, so
   `recover()` can finish and verify the job after a crash at any point.

![Architecture](docs/architecture.png)

## Run the demo

Needs Python 3.9+ and numpy. With no configuration the demo uses SQLite and in-memory stand-ins for
PostgreSQL, MongoDB and the vector index, so it runs on any laptop:

```bash
pip install -r requirements.txt
python app.py          # opens http://127.0.0.1:8765
```

In the browser, pick a patient and compare a naive `DELETE`, a soft delete and the full engine. Then
look at the raw database pages, run the crash test and download the erasure certificate. The
concurrency test needs a real PostgreSQL server.

`python run_demo.py` runs the same comparison in the terminal, and `python tests/run_tests.py` runs
the test suite. To use the real PostgreSQL, pgvector and MongoDB servers (Docker), follow
[TESTING.md](TESTING.md).

## Project

DBMS course project at R. V. College of Engineering, Bengaluru (October to December 2026), being written
up as a research paper (manuscript in preparation).

- **Rakshita Patil:** the first-half prototype: the basic structure, schema, lineage tracking, the
  first erasure engine and the first version of the demo.
- **Riya Aggarwal:** everything after that, which turned the prototype into the research system:
  the real PostgreSQL 16, pgvector (HNSW) and MongoDB 7 backends, raw storage-page probes
  (`erasure/physical.py`), the horizon guard, deadline-aware batched purging
  (`erasure/scheduler.py`), crash-safe recovery (the intent log and `recover()`), the bulk loader
  for 100,000 patients (`erasure/world_bulk.py`), every evaluation in `eval/`, the second half of
  the demo, and the paper (first author).
- Faculty: Pratiba D, Department of Computer Science and Engineering, RVCE.

Tech: Python, PostgreSQL 16, pgvector (HNSW), MongoDB 7, SQL (recursive CTEs, MVCC, VACUUM), numpy.
