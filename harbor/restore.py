"""Recording a restore of Harbor's database from a backup (RC1-784, ADR 0035; PRD NF-01, NF-09, AT-34).

    python -m harbor.restore record --backup-label L --backup-taken-at T --method pg_restore --reason R --actor A
    python -m harbor.restore status RESTORE_ID

A restore discards every row written after the backup. The destination keeps what it did, so the restored statuses
are what Harbor knew at the backup, never proof. `record` runs once, after migrate and before any Harbor process
starts on the restored database, in one transaction:

- refuses unless this is the only client connection (`RESTORE_NOT_ISOLATED`): isolation is at the process level,
  never a flag in the database being restored;
- refuses a database whose migration level the code does not have (`RESTORE_SCHEMA_AHEAD`) or has not reached
  (`RESTORE_NOT_MIGRATED`);
- moves every job's fencing token up by TOKEN_GAP and every sequence by ID_GAP, so no claim token or row id issued
  in the lost window is issued again;
- ends every open session (sign-outs in the window were lost);
- lists every non-terminal intent as a suspect. The submit worker looks a suspect up before any POST.

It changes no intent, case, job state, pause or dataset event. `status` derives, for each suspect, what destination
truth has supplied since: the proof that decided it, or why it is held. Ids, codes and counts only (ADR 0032).
"""

import argparse
import json
import sys
from dataclasses import dataclass
from datetime import datetime

import psycopg
from psycopg.types.json import Jsonb

from harbor import datasets
from harbor.datasets import HttpSandboxControl, Observation, SandboxControl, SandboxUnavailable
from harbor.db import MIGRATIONS, connect
from harbor.hashing import sha256_json
from harbor.settings import Settings

TOKEN_GAP = 1_000_000          # above any number of claims one job can take (retry_policy bounds them per window)
ID_GAP = 1_000_000_000         # above any number of rows one window can write
METHODS = ("pg_restore", "neon_branch_restore", "neon_branch_at_time")
SUSPECT_STATUSES = ("pending", "dispatching", "outcome_unknown")
LOCK_KEY = 7840001             # one recorder at a time


class RestoreRefused(Exception):
    def __init__(self, code: str, message: str, detail: dict | None = None):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.detail = code, message, detail or {}


@dataclass(frozen=True)
class Request:
    backup_label: str
    backup_taken_at: datetime
    method: str
    actor: str
    reason: str

    def fingerprint(self) -> str:
        return sha256_json([self.backup_label, self.backup_taken_at.isoformat(), self.method, self.actor,
                            self.reason.strip()])


def _check_request(r: Request) -> None:
    if r.method not in METHODS:
        raise RestoreRefused("INVALID_METHOD", f"method is one of {', '.join(METHODS)}")
    if not 3 <= len(r.reason.strip()) <= 500:
        raise RestoreRefused("INVALID_REASON", "a reason of 3-500 characters is required")
    if not 3 <= len(r.backup_label) <= 200:
        raise RestoreRefused("INVALID_LABEL", "a backup label of 3-200 characters is required")
    if r.backup_taken_at.tzinfo is None:
        raise RestoreRefused("INVALID_TIME", "the backup time needs a UTC offset")


def _isolated(conn: psycopg.Connection) -> list[int]:
    """Other client connections to this database. Background workers (autovacuum) are not clients."""
    return [r["pid"] for r in conn.execute(
        "SELECT pid FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid() "
        "AND backend_type = 'client backend'").fetchall()]


def _migration_level(conn: psycopg.Connection) -> str:
    known = sorted(p.name for p in MIGRATIONS.glob("*.sql"))
    done = sorted(r["name"] for r in conn.execute("SELECT name FROM schema_migrations").fetchall())
    ahead = [n for n in done if n not in known]
    if ahead:
        raise RestoreRefused("RESTORE_SCHEMA_AHEAD", "the restored database has migrations this code does not; "
                             "run the code it was backed up from", {"unknown_migrations": ahead})
    behind = [n for n in known if n not in done]
    if behind:
        raise RestoreRefused("RESTORE_NOT_MIGRATED", "migrate the restored database before recording it",
                             {"pending_migrations": behind})
    return done[-1]


def _advance_sequences(conn: psycopg.Connection) -> dict[str, int]:
    """Every sequence in the schema moves up by ID_GAP. Returns each one's value after the gap: its floor."""
    floors = {}
    for s in conn.execute("SELECT sequencename, COALESCE(last_value, start_value - increment_by) AS v "
                          "FROM pg_sequences WHERE schemaname = current_schema() ORDER BY sequencename").fetchall():
        floor = s["v"] + ID_GAP
        conn.execute("SELECT setval(format('%%I', %s::text)::regclass, %s, true)", (s["sequencename"], floor))
        floors[s["sequencename"]] = floor
    return floors


def _replay(conn: psycopg.Connection, r: Request) -> dict | None:
    row = conn.execute("SELECT * FROM harbor_restores WHERE backup_label = %s", (r.backup_label,)).fetchone()
    if row is None:
        return None
    if row["fingerprint"].strip() != r.fingerprint():
        raise RestoreRefused("LABEL_REUSED", "this backup label was recorded with other details",
                             {"restore_id": row["id"]})
    return _summary(conn, row)


def _summary(conn: psycopg.Connection, row: dict) -> dict:
    suspects = conn.execute("SELECT intent_id, case_id, job_id, intent_status, case_status "
                            "FROM harbor_restore_suspects WHERE restore_id = %s ORDER BY intent_id",
                            (row["id"],)).fetchall()
    return {"restore_id": row["id"], "backup_label": row["backup_label"],
            "window": {"backup_taken_at": row["backup_taken_at"].isoformat(),
                       "restored_at": row["restored_at"].isoformat()},
            "migration_level": row["migration_level"], "head_epoch": row["head_epoch"],
            "head_dataset": row["head_dataset"], "observed_dataset": row["observed_dataset"],
            "diverged": row["observed_dataset"] is not None and row["observed_dataset"] != row["head_dataset"],
            "token_gap": row["token_gap"], "id_gap": row["id_gap"], "sessions_ended": row["sessions_ended"],
            "suspects": [{**s, "intent_id": str(s["intent_id"]), "case_id": str(s["case_id"])} for s in suspects]}


def record(database_url: str, r: Request, sandbox: SandboxControl | None = None) -> tuple[int, dict]:
    """Record the restore. 201 with the record; 200 for an exact replay of the same label."""
    _check_request(r)
    observed = Observation(None, None)
    if sandbox is not None:   # read before the transaction: no network call while it is open
        try:
            observed = sandbox.observe()
        except SandboxUnavailable:
            observed = Observation(None, None)
    with connect(database_url) as conn, conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_KEY,))
        others = _isolated(conn)
        if others:
            raise RestoreRefused("RESTORE_NOT_ISOLATED", "other sessions are connected to the restored database; "
                                 "stop every Harbor process first", {"connections": len(others)})
        level = _migration_level(conn)
        prior = _replay(conn, r)
        if prior is not None:
            return 200, prior
        conn.execute("UPDATE jobs SET fencing_token = fencing_token + %s WHERE state <> 'cancelled'", (TOKEN_GAP,))
        floors = _advance_sequences(conn)
        ended = conn.execute("UPDATE sessions SET ended_at = clock_timestamp() WHERE ended_at IS NULL").rowcount
        h = datasets.head(conn)
        row = conn.execute(
            "INSERT INTO harbor_restores (backup_label, backup_taken_at, method, actor, reason, fingerprint, "
            "migration_level, head_epoch, head_dataset, observed_dataset, observed_sandbox, token_gap, id_gap, "
            "id_floors, sessions_ended) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "RETURNING *",
            (r.backup_label, r.backup_taken_at, r.method, r.actor, r.reason.strip(), r.fingerprint(), level,
             h["epoch"] if h else None, h["dataset"] if h else None, observed.current, observed.sandbox_id,
             TOKEN_GAP, ID_GAP, Jsonb(floors), ended)).fetchone()
        conn.execute(
            "INSERT INTO harbor_restore_suspects (restore_id, intent_id, case_id, job_id, scope, intent_status, "
            "case_status) SELECT %s, i.id, i.case_id, "
            "(SELECT j.id FROM jobs j WHERE j.intent_id = i.id AND j.kind = 'submit'), i.scope, i.status, c.status "
            "FROM submission_intents i JOIN cases c ON c.id = i.case_id WHERE i.status = ANY(%s)",
            (row["id"], list(SUSPECT_STATUSES)))
        return 201, _summary(conn, row)


def status(database_url: str, restore_id: int) -> dict:
    """For each suspect: what it was at the restore, what it is now, and what the destination supplied since."""
    with connect(database_url) as conn:
        row = conn.execute("SELECT * FROM harbor_restores WHERE id = %s", (restore_id,)).fetchone()
        if row is None:
            raise RestoreRefused("NO_SUCH_RESTORE", f"restore {restore_id} is not recorded here")
        floors = row["id_floors"]
        out = _summary(conn, row)
        for s in out["suspects"]:
            i = conn.execute("SELECT status, confirmed_attempt_id, confirmed_lookup_id FROM submission_intents "
                             "WHERE id = %s", (s["intent_id"],)).fetchone()
            job = conn.execute("SELECT state, hold_reason FROM jobs WHERE id = %s", (s["job_id"],)).fetchone() \
                if s["job_id"] else None
            lookups = conn.execute(
                "SELECT o.classification, count(*) AS n FROM submission_lookups l "
                "JOIN submission_lookup_outcomes o ON o.lookup_id = l.id WHERE l.intent_id = %s AND l.id > %s "
                "GROUP BY o.classification", (s["intent_id"], floors["submission_lookups_id_seq"])).fetchall()
            attempts = conn.execute(
                "SELECT a.id, o.classification, o.replayed FROM submission_attempts a "
                "LEFT JOIN submission_attempt_outcomes o ON o.attempt_id = a.id WHERE a.intent_id = %s AND a.id > %s "
                "ORDER BY a.id", (s["intent_id"], floors["submission_attempts_id_seq"])).fetchall()
            case = conn.execute("SELECT status FROM cases WHERE id = %s", (s["case_id"],)).fetchone()["status"]
            proof = None
            if i["confirmed_lookup_id"] and i["confirmed_lookup_id"] > floors["submission_lookups_id_seq"]:
                proof = {"kind": "lookup", "id": i["confirmed_lookup_id"]}
            elif i["confirmed_attempt_id"] and i["confirmed_attempt_id"] > floors["submission_attempts_id_seq"]:
                replayed = next(a["replayed"] for a in attempts if a["id"] == i["confirmed_attempt_id"])
                proof = {"kind": "create_answer", "id": i["confirmed_attempt_id"], "replayed": replayed}
            s.update({"intent_status_now": i["status"], "case_status_now": case, "proof_since_restore": proof,
                      "lookups_since_restore": {r["classification"]: r["n"] for r in lookups},
                      "posts_since_restore": len(attempts),
                      "job": {"state": job["state"], "hold_reason": job["hold_reason"]} if job else None,
                      "decided": i["status"] in ("confirmed", "rejected_no_create")})
        return out


def _sandbox(settings: Settings) -> SandboxControl | None:
    if not (settings.erp_url and settings.erp_token):
        return None
    return HttpSandboxControl(settings.erp_url, settings.erp_token, settings.erp_reset_token or "")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m harbor.restore", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="command", required=True)
    rec = sub.add_parser("record", help="record a restore before any Harbor process starts")
    rec.add_argument("--backup-label", required=True)
    rec.add_argument("--backup-taken-at", required=True, type=datetime.fromisoformat,
                     help="ISO 8601 with offset: pg_restore -l's 'Archive created at', or the Neon restore point")
    rec.add_argument("--method", required=True, choices=METHODS)
    rec.add_argument("--reason", required=True)
    rec.add_argument("--actor", required=True)
    st = sub.add_parser("status", help="what destination truth has decided for each suspect")
    st.add_argument("restore_id", type=int)
    args = ap.parse_args(argv)
    settings = Settings.from_env()
    try:
        if args.command == "record":
            code, out = record(settings.database_url, Request(args.backup_label, args.backup_taken_at, args.method,
                                                              args.actor, args.reason), _sandbox(settings))
        else:
            code, out = 200, status(settings.database_url, args.restore_id)
    except RestoreRefused as exc:
        print(json.dumps({"code": exc.code, "message": exc.message, **exc.detail}, default=str), file=sys.stderr)
        return 2
    print(json.dumps(out, indent=2, default=str))
    return 0 if code in (200, 201) else 1


if __name__ == "__main__":
    sys.exit(main())
