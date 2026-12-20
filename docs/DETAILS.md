# Technical details

Lineage-driven erasure across PostgreSQL, MongoDB and a vector index, with verification and a
tamper-evident audit proof.

## Run the visual demo (recommended for the review)

```
python app.py
```

Opens a web page in your browser (http://127.0.0.1:8765) with the lineage graph, the three delete
methods as buttons, leakage bars, the erasure certificate and a tamper test. Press Ctrl+C in the
terminal to stop it. It runs the same engine as the terminal demo.

On the page you can also:
- **Download the erasure certificate** after a lineage run (A4 page; choose "Save as PDF" in the print window, or save as HTML).
- **See the database** in the Database viewer: every PostgreSQL table, the MongoDB collections and the vector index, live. After a soft delete the soft-deleted "ghost" vectors show at the top in red. The button at the bottom downloads the relational data as a SQLite `.db` file you can open in DB Browser for SQLite.
- Pick any of the 30 patients: each has a different amount of data, so the soft-delete result differs per patient (naive DELETE is always 100% and the lineage engine always 0%).
- **Disk & SQL tab, "Is it really gone from the disk?"**: run the same raw-page check after three methods:
  4. lineage without a disk cleanup (the name is shown in a hex dump of the real 8 KB page; every patient leaves items and the name behind, e.g. patient 30 shows 3 of 10 items),
  5. lineage + plain VACUUM (in this demo's SQLite stand-in, VACUUM rewrites the whole file, so nothing is left for any of the 30 patients; on real PostgreSQL plain VACUUM does leave traces: see "Results on PostgreSQL" below and the research table in the demo),
  3. our engine with VACUUM FULL (0 items, nothing found in any raw page).
- **Concurrency & crash tab** (animated, built from the real result; the database rows are under
  "Show the database rows behind this animation"):
  - *Concurrency test*: a second session holds an open transaction (shown live from `pg_stat_activity`).
    Run 1 purges without the guard: VACUUM FULL keeps the dead row, the verifier refuses the certificate.
    Run 2 uses the horizon guard: the purge waits, the other session commits, VACUUM FULL rewrites the
    page without the row, certified clean. Needs the real PostgreSQL (about 35 s).
  - *Crash test*: the plan is written to `deletion_task` first, the engine crashes halfway (one item
    deleted but not yet ticked), `recover()` finishes the remaining tasks and the request is certified.
- Stop the demo with **Ctrl+C** (not Ctrl+Z: that only pauses it and keeps the database locked).

## Use the real Kaggle dataset (Medical Transcriptions / MTSamples)

1. Download it from Kaggle and save the CSV as `data/mtsamples.csv` (see `data/README.txt`; check the dataset's licence).
2. `python app.py`, then change **Data source** to "Kaggle: Medical Transcriptions". Terminal: `python run_demo.py --mtsamples`.

The notes are real, de-identified text and are used unchanged. The dataset has no patient identity, so the demo
attaches made-up patient names to groups of notes. Because the real notes do not contain those names, the
"name found in documents" check can only fire through the cached answers and summaries, so naive DELETE may
show slightly below 100% for a patient. `tests/make_fixture.py` generates a small file in the same layout
for testing without the download; it is test data, not the real dataset.

## Run the terminal demo

```
python run_demo.py
```

Needs only Python 3.9+ and `numpy`. With no configuration it uses SQLite (stand-in for
PostgreSQL) and an in-memory document store (stand-in for MongoDB), so it works on any laptop.

## Run it on the real databases

PostgreSQL 16 with pgvector, and MongoDB 7, in Docker (local only, no passwords; testing only):

```
docker run -d --name erasure-pg16 -p 127.0.0.1:55432:5432 -e POSTGRES_HOST_AUTH_METHOD=trust -e POSTGRES_DB=erasure pgvector/pgvector:pg16
docker run -d --name erasure-mongo7 -p 127.0.0.1:57017:27017 mongo:7
pip install psycopg2-binary pymongo numpy
export PG_DSN="postgresql://postgres@127.0.0.1:55432/erasure"        # relational store
export MONGO_URI="mongodb://127.0.0.1:57017"                         # document store
export PGVECTOR_DSN="postgresql://postgres@127.0.0.1:55432/erasure"  # vector index (HNSW)
python3 run_demo.py                   # banner at the top shows which backends are active
```

Any subset of the three variables works; unset ones fall back to SQLite / in-memory stand-ins.
Each run drops and recreates schema `public` and `vecstore` and the MongoDB database
`erasure_demo`, so never point these at data you care about. The extensions (`pageinspect`,
`vector`) live in schema `ext`. The page scans need a PostgreSQL superuser (the Docker
`postgres` user is one). `PGVECTOR_PURGE=lazy` makes the vector purge use plain VACUUM.

Tested on PostgreSQL 16.16 + pgvector 0.8.7 + MongoDB 7.0.48 (and PostgreSQL 16.15 without
pgvector for the PostgreSQL-only results).

## What was built in the first half

| Part | File | Status |
|---|---|---|
| PostgreSQL metadata schema (8 metadata tables + 1 application table) | `erasure/schema.sql` | done |
| Synthetic hospital data across the 3 stores, lineage registered during ingestion | `erasure/world.py`, `erasure/lineage.py` | done |
| Cascading erasure engine (recursive lineage walk, per-store hard delete, tasks, deadline) | `erasure/engine.py` | done |
| Vector index with soft and hard delete | `erasure/vectorstore.py` | done (exact-search stand-in for HNSW) |
| Verifier (id lookup, retrieval probe, raw scan) | `erasure/verifier.py` | done |
| Hash-chained audit proof | `erasure/proof.py` | done |
| Baselines (naive DELETE, soft delete) | `erasure/baselines.py` | done |
| Comparison and end-to-end demo (terminal) | `run_demo.py` | done |
| Visual web demo (graph, buttons, certificate, tamper test) | `app.py`, `ui/index.html` | done |

## Second half: three research contributions (A, B, C)

| | Contribution | Files | Evaluation |
|---|---|---|---|
| **A** | **Physical residue below the query layer.** After DELETE/UPDATE the old bytes stay in the database pages (SQLite free space, PostgreSQL dead tuples). A page-level probe reads raw storage; VACUUM sanitizes it. | `erasure/physical.py` | `eval/eval_a_physical.py` |
| **B** | **Deadline-aware batched purging.** Erasure runs in two phases: *logical* (immediately unreachable) and *physical* (index rebuild + VACUUM + page probes + certificate). Physical purges are batched by a scheduler that guarantees every legal deadline. | `erasure/scheduler.py`, `ErasureEngine.purge` | `eval/eval_b_scheduling.py` |
| **C** | **Crash-safe erasure.** The deletion plan and verifier fingerprints are written in one transaction before anything is deleted (intent log, `erasure_scratch`); `recover()` resumes after a crash at any point and can still verify items deleted before it. | `erasure/engine.py` | `eval/eval_c_crash.py` |

Schema: two tables added to the synopsis' nine (`purge_batch`, `erasure_scratch`), plus request
states `logical`/`completed`, a `physical` probe type, and `UNIQUE (request_id, item_id)` on tasks.
`erasure/engine_legacy.py` is the first-half engine, kept unchanged as the baseline for eval C.

### Run the evaluations

```
python eval/eval_a_physical.py        # ~10 s
python eval/eval_b_scheduling.py      # ~75 s (120-day simulation, 1,500 subjects)
python eval/eval_c_crash.py           # ~2 s (every crash point)
python eval/eval_a2_horizon.py        # PostgreSQL only: open transactions vs VACUUM FULL
python tests/run_tests.py             # demo + all three in --quick mode
```

Each script prints a Markdown table, saves `results/<name>.csv` and asserts the claims it makes.
File suffixes name the real backends used (`_pg`, `_mongo`, `_pgvector`; none = SQLite and
stand-ins) and `_quick` marks quick mode.

### Results on SQLite (in-memory stand-ins for MongoDB and the vector index, synthetic data)

- **A:** after logical erasure, the erased person's name is still in the raw database pages
  for 96-100% of subjects; after VACUUM, 0%. Ordinary INSERTs cause B-tree page splits that
  leave stale copies of rows (88% of subjects at 100 patients, 24% at 500, 0% at 2,000 in our
  runs). `PRAGMA secure_delete` does not remove these, so VACUUM is still needed.
- **B:** over 120 days (369 requests, 30% with 7-day deadlines): eager purging = 369 purges;
  deadline-aware = 16 purges, 0 missed deadlines, max 9.5 days on disk; a deadline-blind
  30-day period = 4 purges but 91 missed deadlines. In this mix, deadline-aware is close to a
  well-chosen 7-day period. Its benefit is that it never needs the period hand-tuned.
- **C:** the new engine reached a correct, verified certificate at 111/111 injected crash points.
  The legacy engine was never correct after a crash: 23/38 retries issued a certificate without
  being able to verify the items it had already deleted, and 15/38 retries crashed.

### Results on PostgreSQL 16.15 (same data and stand-ins; files `results/*_pg.csv`)

- **A:** residue on PostgreSQL is *opportunistic*. Ordinary reads prune and compact pages, which
  overwrites most dead tuples. So without any VACUUM, the erased name was still in the pages for
  56% / 28% / 0% of subjects at 100 / 500 / 2,000 patients. **Plain (lazy) VACUUM still left it
  for 4%** (at 100 and 500): compaction slides live tuples over dead ones, but a dead tuple at
  the edge of the free space (e.g. the last tuple inserted on its page) is never overwritten.
  This was reproduced in isolation with `pageinspect`. **VACUUM FULL: 0% in every run**, at 6-8x
  the cost of lazy VACUUM (380-740 ms per purge vs 46-116 ms).
- **B:** with real VACUUM FULL costs, batching matters much more than on SQLite. Over the same
  120 days and 369 requests, eager purging took **206 s** of purge time (369 VACUUM FULLs).
  Deadline-aware took **11 s** (16 purges, 19x less) with 0 missed deadlines and at most
  9.5 days on disk. A deadline-blind 30-day period took 5 s but missed 91 deadlines.
- **C:** identical to SQLite: 111/111 crash points correct for the new engine, 0/38 for the
  legacy engine (23 certificates issued without verification, 15 retry crashes).
- Measurement note: the probe's own SELECTs can trigger page pruning, so a probe can slightly
  change what it measures. The VACUUM FULL result (0%) is unaffected.

### Results on PostgreSQL 16.16 + pgvector 0.8.7 (HNSW) + MongoDB 7.0 (`results/*_pg_mongo_pgvector.csv`)

- **Ghost vectors in a real HNSW index.** After the logical DELETE, the vector no longer
  appears in any search (0/29), but its bytes are still in the table (29/29) **and in the
  HNSW index** (29/29). Plain VACUUM cleaned the index but left the bytes in table free space
  for 4/29; VACUUM FULL removed every copy (standalone test, 3,000 vectors).
- **The index copy is not byte-identical.** For cosine indexes pgvector stores a re-normalised
  vector; for ~25% of vectors not a single float matches the table copy, so an exact-byte
  probe misses about a third of index copies. The probe therefore slides the vector over the
  page's float32 values and matches at cosine >= 0.999 (100/100 live vectors found, 0/30 false
  positives). This matters for anyone auditing vector deletion forensically.
- **A (full stack):** VACUUM FULL left 0% residue (names and vectors) at 100/500/2,000 patients.
  Plain VACUUM left ghost vectors for **56% / 44% / 40%** of erased subjects (always in table
  free space, never in the HNSW index), with the name in pages for 4% / 4% / 0%.
- **A2: one open transaction defeats VACUUM FULL.** PostgreSQL keeps dead tuples that any open
  transaction might still see, so a single idle session (a report, an idle-in-transaction
  connection) makes VACUUM FULL copy the erased rows and vectors into the rebuilt table and
  index. With such a session open and no guard, 5/5 erasures left the name and 1-4 ghost
  vectors on disk (the physical probe refused all 5 certificates). The engine now has a
  **horizon guard**: before purging it checks `pg_stat_activity` for sessions holding an xid or
  snapshot. If any remain after a 5-second wait, it postpones the batch (requests stay `logical`)
  and reports them. With the guard: 5/5 postponed, then certified clean once the session ended.
  The same effect is why the legacy engine (which keeps its own transaction open) cannot
  certify on real PostgreSQL.
- **MongoDB:** text search, deletion and `compact` work on the real server; all evaluations pass
  with it.
- **C (full stack):** the new engine recovered correctly at 111/111 crash points. The legacy
  engine was correct 0/38 times: 23 retries refused to certify (its own open transaction kept
  the dead vectors, see A2), 15 retries crashed.
- **B (quick mode: 400 patients, 60 days, 122 requests):** 0 missed deadlines for eager and
  deadline-aware (26 for a 30-day period). Eager purging took **158 s**; deadline-aware took
  **8.7 s** (5 purges, **18x less**). This needs the batched ghost-vector probe: the probe
  reads every table and HNSW index page once per batch and compares all of the batch's vectors
  in one matrix product (`PgVectorStore.raw_scan_many`). Before that, it scanned all pages once
  *per vector*, verification cost grew with batch size, and batching saved only 3.7x. The
  batched probe gives the same answer as the per-vector one for every vector tested (129:
  live, deleted, partly purged, never stored) and is 26x faster for 129 vectors.

## Final round: stronger baselines, logs, repeats, real embeddings, scale

| Eval | Script | What it shows (PostgreSQL 16 + pgvector + MongoDB 7) |
|---|---|---|
| D stronger baselines | `eval/eval_d_baselines.py` | Lineage-complete deletion with no purge leaves **26.4%** of items recoverable (name in pages for 100% of patients), lazy VACUUM 7.4%, the full engine **0%** (30 patients) |
| E logs and files | `eval/eval_e_logs_files.py` | After certified erasure: MongoDB data files 0%, **MongoDB journal 100%**, PostgreSQL WAL **0–80%** of erased names |
| Repeats | `eval/eval_repeats.py` | 5 seeds (SQLite) / 3 seeds (real stack): every conclusion holds in every run; full engine 0.0 ± 0.0% |
| F scale | `eval/eval_f_scale.py` | With all-MiniLM-L6-v2: 1,000 / 10,000 / 100,000 patients, every request certified (21/21, 21/21, 11/11), 0% left after one batched purge; batching 42x / 58x / 7x cheaper; at 100,000 patients (842,944 items) one purge takes ~12 min and the lineage query ~30 ms |
| D with real model | `EMBEDDER=minilm python eval/eval_d_baselines.py [--mtsamples]` | Same ordering on synthetic data and on real Kaggle notes (engine 0% on the Kaggle notes) |

New parts of the engine:
- `erasure/embedder.py`: `EMBEDDER=minilm` uses the neural model all-MiniLM-L6-v2 (384 dims, offline from
  the local Hugging Face cache); default stays the hashed 256-dim embedder.
- `erasure/world_bulk.py`: bulk loader (COPY / insert_many / one HNSW build) for 10,000-100,000+ patients.
- Verifier threshold: 0.99 for the hashed embedder, **0.9999 for the neural one**. With MiniLM, 10% of
  vectors at 10,000 patients have another patient's vector at cosine >= 0.99 (max 0.9968), which caused a
  false "leftover" alarm at 0.99 (`results/near_duplicates_minilm_10k.csv`).
- Purge retry: if the probes find residue after a purge (a snapshot that appeared after the horizon
  guard, e.g. autovacuum ANALYZE), the engine waits for the horizon and purges again, up to 3 times.
- Parallel index builds are disabled per session (`max_parallel_maintenance_workers=0`): Docker's 64 MB
  `/dev/shm` is too small for them.
- `MONGO_BLOCK_COMPRESSOR=none` creates the collections uncompressed (used by eval E); the MongoDB
  database name can be given in `MONGO_URI` (`mongodb://host:port/<name>`).


### Limitations

- Logs are measured, not erased: MongoDB's journal and PostgreSQL's WAL can still hold erased data after
  certification (eval E). Replicas and backups are not covered; nor is OS/SSD-level remanence.
- The horizon guard does not check prepared transactions or replication slots.
- HNSW recall/latency as a function of the tombstone fraction is not measured.
- The crash is simulated in-process (exception + rollback), not a killed process.
- Shared summaries are deleted whole, which also removes other patients' data (collateral).
