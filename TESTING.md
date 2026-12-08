# How to check that everything works

Run every command from this folder:

```bash
cd erasure-engine
```

Python 3.10+ and these packages are needed (once):

```bash
pip install psycopg2-binary pymongo numpy
```

## Level 1 — quick check, no databases needed (about 15 s)

Uses SQLite and in-memory stand-ins for MongoDB and the vector index.

```bash
python3 tests/run_tests.py
```

Expected output, four lines, all PASS:

```
PASS run_demo.py
PASS eval/eval_a_physical.py --quick
PASS eval/eval_b_scheduling.py --quick
PASS eval/eval_c_crash.py --quick
```

Each script checks its own claims with assertions, so PASS means the result held, not just
"it ran". If something fails, the script's last output and error are printed under FAIL.

## Level 2 — the real databases: PostgreSQL 16 + pgvector + MongoDB 7 (about 10 min)

1. Start Docker Desktop. Then start the two databases. The first time only, create them:

```bash
docker run -d --name erasure-pg16 -p 127.0.0.1:55432:5432 -e POSTGRES_HOST_AUTH_METHOD=trust -e POSTGRES_DB=erasure pgvector/pgvector:pg16
```

```bash
docker run -d --name erasure-mongo7 -p 127.0.0.1:57017:27017 mongo:7
```

   After that, they only need starting:

```bash
docker start erasure-pg16 erasure-mongo7
```

2. Point the project at them (in the same terminal window you run the tests from):

```bash
export PG_DSN="postgresql://postgres@127.0.0.1:55432/erasure" MONGO_URI="mongodb://127.0.0.1:57017" PGVECTOR_DSN="postgresql://postgres@127.0.0.1:55432/erasure"
```

3. Check the banner says the real stores are in use:

```bash
python3 run_demo.py | head -8
```

   It should show `Relational store : postgres`, `Document store : mongo` and `Vector store : pgvector`.
   If it says `sqlite` or `memory`, the export in step 2 was not done in this window.

   Close the web demo (`app.py`, Ctrl+C) before running the tests: it uses the same databases,
   and its open connection makes the tests wait and then fail with "lock timeout".
   (To keep both running, give the tests their own databases: create one with
   `docker exec erasure-pg16 psql -U postgres -c "CREATE DATABASE erasure_test"` and use
   `.../erasure_test` at the end of all three addresses above.)

4. Run the same suite against the real databases (about 8 min; eval B is the slow one):

```bash
python3 tests/run_tests.py
```

   Expect the same four PASS lines.

5. Run the PostgreSQL-only test for the open-transaction (xmin horizon) problem (about 1 min):

```bash
python3 eval/eval_a2_horizon.py
```

   Expect a table with 15 rows and no error. Look for:
   - "no open transaction" — certified True, name_in_pages False, ghost_vectors 0
   - "open transaction, no guard" — certified False, name_in_pages True (the residue is caught)
   - "open transaction, horizon guard" — postponed True, then certified True and clean

6. Stop the databases when done:

```bash
docker stop erasure-pg16 erasure-mongo7
```

## Level 3 — the visual demo (for the review)

```bash
python3 app.py
```

It opens http://127.0.0.1:8765. Pick a patient and press the three delete buttons:
naive DELETE leaks 100%, soft delete leaks part, the lineage engine leaks 0% and issues a
certificate. Run the tamper test; it must report the proof as broken. Ctrl+C stops it
(Ctrl+Z only pauses it and keeps the database locked).

With the real databases, also check:
- Disk & SQL tab, patient 30: method 4 shows the name in a hex dump, method 5 leaves items, method 3 shows 0 and "Nothing found".
- Concurrency test: Run 1 ends "NOT CERTIFIED · status = failed", Run 2 ends "CERTIFIED CLEAN".
- Crash test: ends with all tasks ticked, status completed, "CERTIFIED CLEAN".

### If the demo says "The database is in use by another program"

An older copy of `app.py` (or a test run) is still running and holding the database. When
`app.py` starts on a port other than 8765 (for example "running at http://127.0.0.1:8766"),
that is the sign: the old one still has port 8765. Stop it with Ctrl+C in its terminal, or
if that terminal is gone, this stops every running copy of the demo:

```bash
pkill -f "app.py"
```

Then start `python3 app.py` again.

## Full-size evaluations (the numbers in the paper)

Without `--quick`, each evaluation runs at full size and writes `results/<name>.csv`
(with `_pg`, `_mongo`, `_pgvector` added when the real stores are used). These take longer
(eval B full size: about 30–60 min on the real databases).

```bash
python3 eval/eval_a_physical.py
```

```bash
python3 eval/eval_b_scheduling.py
```

```bash
python3 eval/eval_c_crash.py
```

Experiments added in the final round (real stack; set the three addresses first):

```bash
python3 eval/eval_d_baselines.py
```

```bash
python3 eval/eval_e_logs_files.py
```

```bash
python3 eval/eval_repeats.py --seeds 3 --only D
```

With the neural embedding model (already cached on this laptop) and the real Kaggle notes:

```bash
EMBEDDER=minilm python3 eval/eval_d_baselines.py --mtsamples
```

Scale (1,000 / 10,000 / 100,000 patients; the 100,000 size takes about an hour and a half):

```bash
EMBEDDER=minilm python3 eval/eval_f_scale.py
```

## What is in this folder

| Folder / file | What it holds |
|---|---|
| `erasure/` | The engine: schema, lineage, two-phase erasure, verifier, page probes, scheduler, stores |
| `eval/` | Evaluations A (physical residue), A2 (open-transaction horizon), B (scheduling), C (crash recovery), D (stronger baselines), E (logs and MongoDB files), F (scale), repeats |
| `tests/` | `run_tests.py` (the suite above) and the MTSamples-format test fixture |
| `results/` | CSV result tables of every run |
| `app.py`, `ui/` | Web demo |
| `run_demo.py` | Terminal demo |
| `data/` | Where to put the Kaggle MTSamples dataset (not included; see `data/README.txt`) |
| `docs/` | ER and architecture diagrams, and `DETAILS.md` (all results and design notes) |
| `experiments/` | First SQLite residue probe |
