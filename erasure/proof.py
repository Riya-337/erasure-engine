"""Part 4: tamper-evident audit proof.

One SHA-256 certificate per completed request, hash-chained to the previous certificate
(each hash includes the previous one), so editing any past task, probe or proof breaks
the chain from that point onward. Contains no personal data: only ids and results.
"""
import hashlib
import json

from .lineage import to_utc_iso

GENESIS = "0" * 64


def _payload(rel, request_id, issued_at):
    req = rel.query("SELECT request_id, subject_id, requested_at, deadline "
                    "FROM erasure_request WHERE request_id = ?", (request_id,))[0]
    tasks = rel.query("SELECT item_id, status FROM deletion_task "
                      "WHERE request_id = ? ORDER BY task_id", (request_id,))
    probes = rel.query(
        "SELECT p.task_id, p.probe_type, p.residual_found FROM verification_probe p "
        "JOIN deletion_task t ON t.task_id = p.task_id "
        "WHERE t.request_id = ? ORDER BY p.probe_id", (request_id,))
    for p in probes:
        p["residual_found"] = bool(p["residual_found"])
    req["requested_at"] = to_utc_iso(req["requested_at"])   # same text on PG and SQLite
    req["deadline"] = to_utc_iso(req["deadline"])
    return json.dumps({"request": req, "tasks": tasks, "probes": probes,
                       "issued_at": to_utc_iso(issued_at)}, sort_keys=True,
                      separators=(",", ":"))


def _hash(prev, payload):
    return hashlib.sha256((prev + payload).encode()).hexdigest()


def issue_proof(rel, request_id, issued_at):
    last = rel.query("SELECT proof_hash FROM audit_proof ORDER BY proof_id DESC LIMIT 1")
    prev = last[0]["proof_hash"] if last else GENESIS
    h = _hash(prev, _payload(rel, request_id, issued_at))
    rel.execute("INSERT INTO audit_proof (request_id, proof_hash, issued_at) VALUES (?, ?, ?)",
                (request_id, h, issued_at))
    return h


def verify_chain(rel):
    """Recompute every proof from the stored data. Returns [(proof_id, ok)]."""
    out, prev = [], GENESIS
    for row in rel.query("SELECT proof_id, request_id, proof_hash, issued_at "
                         "FROM audit_proof ORDER BY proof_id"):
        ok = _hash(prev, _payload(rel, row["request_id"], row["issued_at"])) == row["proof_hash"]
        out.append((row["proof_id"], ok))
        prev = row["proof_hash"]
    return out
