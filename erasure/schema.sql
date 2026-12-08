-- PostgreSQL metadata schema for the lineage-driven erasure engine (3NF).
-- 9 entities from the synopsis + 2 added for the second half: PURGE_BATCH (deadline-aware
-- batched physical purge, contribution B) and ERASURE_SCRATCH (crash-safe recovery, C).
-- Written in PostgreSQL dialect. The SQLite fallback used for the zero-setup demo
-- translates BIGSERIAL / TIMESTAMPTZ automatically (see db.py).

CREATE TABLE IF NOT EXISTS store (
    store_id     INTEGER     PRIMARY KEY,
    store_type   VARCHAR(10) NOT NULL CHECK (store_type IN ('postgres', 'mongo', 'vector')),
    delete_mode  VARCHAR(10) NOT NULL CHECK (delete_mode IN ('soft', 'hard'))
);

CREATE TABLE IF NOT EXISTS data_subject (
    subject_id    BIGSERIAL PRIMARY KEY,
    name          VARCHAR(100) NOT NULL,
    jurisdiction  VARCHAR(10)  NOT NULL CHECK (jurisdiction IN ('IN-DPDP', 'EU-GDPR'))
);

-- One physical purge run (index rebuild + storage sanitization) covering one or more requests.
CREATE TABLE IF NOT EXISTS purge_batch (
    batch_id     BIGSERIAL PRIMARY KEY,
    policy       VARCHAR(20) NOT NULL,
    started_at   TIMESTAMPTZ NOT NULL,
    n_requests   INTEGER     NOT NULL CHECK (n_requests > 0),
    time_ms      NUMERIC(12, 3)
);

CREATE TABLE IF NOT EXISTS erasure_request (
    request_id    BIGSERIAL PRIMARY KEY,
    subject_id    BIGINT      NOT NULL REFERENCES data_subject(subject_id),
    requested_at  TIMESTAMPTZ NOT NULL,
    deadline      TIMESTAMPTZ NOT NULL,
    -- received -> running -> logical (unreachable, bytes may remain) -> completed (purged + proven)
    status        VARCHAR(10) NOT NULL CHECK (status IN ('received', 'running', 'logical', 'completed', 'failed')),
    logical_at    TIMESTAMPTZ,
    purged_at     TIMESTAMPTZ,
    batch_id      BIGINT      REFERENCES purge_batch(batch_id)
);
CREATE INDEX IF NOT EXISTS idx_request_status ON erasure_request(status);


-- Every source or derived item. Derived items (embeddings, cached answers, summaries)
-- have subject_id NULL: their ownership is inferred through LINEAGE_EDGE, so an item
-- built from several people's data is handled correctly.
CREATE TABLE IF NOT EXISTS data_item (
    item_id     BIGSERIAL PRIMARY KEY,
    subject_id  BIGINT       REFERENCES data_subject(subject_id),
    store_id    INTEGER      NOT NULL REFERENCES store(store_id),
    kind        VARCHAR(10)  NOT NULL CHECK (kind IN ('source', 'derived')),
    store_ref   VARCHAR(200) NOT NULL,
    UNIQUE (store_id, store_ref)
);

-- Junction table resolving the many-to-many DERIVED_FROM relation between items.
CREATE TABLE IF NOT EXISTS lineage_edge (
    parent_item_id  BIGINT      NOT NULL REFERENCES data_item(item_id),
    child_item_id   BIGINT      NOT NULL REFERENCES data_item(item_id),
    created_at      TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (parent_item_id, child_item_id),
    CHECK (parent_item_id <> child_item_id)
);
CREATE INDEX IF NOT EXISTS idx_lineage_parent ON lineage_edge(parent_item_id);
CREATE INDEX IF NOT EXISTS idx_lineage_child  ON lineage_edge(child_item_id);

CREATE TABLE IF NOT EXISTS deletion_task (
    task_id     BIGSERIAL PRIMARY KEY,
    request_id  BIGINT      NOT NULL REFERENCES erasure_request(request_id),
    item_id     BIGINT      NOT NULL REFERENCES data_item(item_id),
    status      VARCHAR(10) NOT NULL CHECK (status IN ('pending', 'done', 'failed')),
    attempts    INTEGER     NOT NULL DEFAULT 0,
    time_ms     NUMERIC(10, 3),
    UNIQUE (request_id, item_id)
);
CREATE INDEX IF NOT EXISTS idx_task_request ON deletion_task(request_id);

CREATE TABLE IF NOT EXISTS verification_probe (
    probe_id        BIGSERIAL PRIMARY KEY,
    task_id         BIGINT      NOT NULL REFERENCES deletion_task(task_id),
    probe_type      VARCHAR(10) NOT NULL CHECK (probe_type IN ('id_lookup', 'retrieval', 'raw_scan', 'physical')),
    residual_found  BOOLEAN     NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_probe_task ON verification_probe(task_id);

-- Crash-safe scratch space: the verifier fingerprints (document text, vector bytes) and the
-- subject's name, written in the same transaction as the deletion plan so that a crash
-- mid-erasure can still be verified after recovery. Payloads are XOR-masked with a
-- per-request key so the physical probe never matches its own scratch copy; rows are
-- removed with secure deletion when the request completes. (item_id NULL = subject name.)
CREATE TABLE IF NOT EXISTS erasure_scratch (
    scratch_id  BIGSERIAL PRIMARY KEY,
    request_id  BIGINT      NOT NULL REFERENCES erasure_request(request_id),
    item_id     BIGINT      REFERENCES data_item(item_id),
    mask_key    BYTEA       NOT NULL,
    payload     BYTEA
);
CREATE INDEX IF NOT EXISTS idx_scratch_request ON erasure_scratch(request_id);

CREATE TABLE IF NOT EXISTS audit_proof (
    proof_id    BIGSERIAL PRIMARY KEY,
    request_id  BIGINT      NOT NULL UNIQUE REFERENCES erasure_request(request_id),
    proof_hash  CHAR(64)    NOT NULL,
    issued_at   TIMESTAMPTZ NOT NULL
);

-- Application table (not part of the 9 metadata entities): the relational source data
-- that a plain DELETE would remove.
CREATE TABLE IF NOT EXISTS patient_record (
    record_id   BIGSERIAL PRIMARY KEY,
    subject_id  BIGINT       NOT NULL REFERENCES data_subject(subject_id),
    full_name   VARCHAR(100) NOT NULL,
    dob         VARCHAR(10),
    diagnosis   VARCHAR(100)
);
