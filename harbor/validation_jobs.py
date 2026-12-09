"""Validate jobs (RC1-744, RC1-759): queued with each revision and again on request (revalidate), at most one pending
per revision, claimed from the shared jobs table with SKIP LOCKED.

Facts are read outside any database transaction: a network call to the ERP (harbor.erp_facts), with its own bounded
retries. A read that still fails is written as an incomplete report with unknown checks, not retried as a job. The
report and its exceptions are then written in one transaction that also finishes the job, under the job's fencing
token, so a worker whose lease was taken over cannot write a second report for the same claim. A revision that has
been superseded while its job waited is still validated: the report stays linked to the revision it checked, and
only a report on the current revision can count for approval (RC1-747).
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

import psycopg
from psycopg.types.json import Jsonb

from harbor.exception_history import record as record_history
from harbor.hashing import sha256_json
from harbor.revisions import SERVICE_ACTOR, reference
from harbor.validation import FactsSource, Report, validate

log = logging.getLogger("harbor.validation")

LEASE_SECONDS = 60
MAX_CLAIMS = 3

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class ValidateClaim:
    job_id: int
    case_id: str
    revision_id: int
    token: int
    claims: int


class StaleClaim(Exception):
    """This worker's lease was taken over; it must not write a report."""


def claim(conn: psycopg.Connection) -> ValidateClaim | None:
    with conn.transaction():
        row = conn.execute(
            "UPDATE jobs SET state = 'running', attempts = attempts + 1, fencing_token = fencing_token + 1, "
            "lease_until = now() + make_interval(secs => %s), updated_at = now() "
            "WHERE id = (SELECT id FROM jobs WHERE kind = 'validate' AND (state = 'queued' "
            "            OR (state = 'running' AND lease_until < now())) "
            "            ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1) "
            "RETURNING id, case_id, revision_id, fencing_token, attempts", (LEASE_SECONDS,)).fetchone()
    if row is None:
        return None
    return ValidateClaim(row["id"], str(row["case_id"]), row["revision_id"], row["fencing_token"], row["attempts"])


def _fence(conn: psycopg.Connection, c: ValidateClaim) -> None:
    row = conn.execute("SELECT 1 FROM jobs WHERE id = %s AND fencing_token = %s AND state = 'running' FOR UPDATE",
                       (c.job_id, c.token)).fetchone()
    if row is None:
        raise StaleClaim(f"job {c.job_id} token {c.token}")


def _finish(conn: psycopg.Connection, c: ValidateClaim, state: str, hold_reason: str | None) -> None:
    conn.execute("UPDATE jobs SET state = %s, hold_reason = %s, lease_until = NULL, updated_at = now() "
                 "WHERE id = %s", (state, hold_reason, c.job_id))


def store_report(conn: psycopg.Connection, case_id: str, revision_id: int, report: Report, actor: str) -> int:
    """Inside a transaction: insert the report and its exceptions. Returns the report id."""
    body = report.to_json()
    row = conn.execute(
        "INSERT INTO validation_reports (case_id, revision_id, ruleset_version, reference_version, facts, "
        "facts_observed_at, validated_at, complete, approvable, report, report_sha256, created_by) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (case_id, revision_id, report.ruleset_version, report.reference_version, Jsonb(report.facts),
         report.facts["observed_at"], report.validated_at, report.complete, report.approvable, Jsonb(body),
         sha256_json(body), actor)).fetchone()
    for e in report.exceptions:
        scope = {"line": e["line"], "lines": e["lines"] or ([e["line"]] if e["line"] is not None else []),
                 "field": e["field"], "sku": e["sku"]}
        conn.execute(
            "INSERT INTO validation_exceptions (report_id, revision_id, exception_key, code, rule, severity, "
            "outcome, line, field, sku, scope, message, detail, evidence) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (row["id"], revision_id, e["key"], e["code"], e["rule"], e["severity"], e["outcome"], e["line"],
             e["field"], e["sku"], Jsonb(scope), e["message"], Jsonb(e["detail"]), Jsonb(e["evidence"])))
    return row["id"]


def build_report(conn: psycopg.Connection, revision_id: int, facts_source: FactsSource, clock: Clock) -> Report:
    rev = conn.execute("SELECT payload, rule_versions FROM revisions WHERE id = %s", (revision_id,)).fetchone()
    ref = reference(rev["rule_versions"]["reference"])
    payload = rev["payload"]
    resolution = payload["resolution"]
    skus = sorted({ln["sku"] for ln in resolution["lines"] if ln.get("sku")})
    facts = facts_source.fetch(resolution["customer"]["customer_id"], skus)
    return validate(ref, payload, facts, clock())


def process(conn: psycopg.Connection, c: ValidateClaim, facts_source: FactsSource,
            clock: Clock = utc_now) -> int | None:
    """Validate one claimed revision. Returns the report id, or None when the job was held."""
    if c.claims > MAX_CLAIMS:
        with conn.transaction():
            _fence(conn, c)
            _finish(conn, c, "held", "WORKER_LOST")
        return None
    report = build_report(conn, c.revision_id, facts_source, clock)
    with conn.transaction():
        _fence(conn, c)
        report_id = store_report(conn, c.case_id, c.revision_id, report, SERVICE_ACTOR)
        # Exception history (RC1-746) under the case row lock, after the job row: the same order as every writer.
        record_history(conn, c.case_id, c.revision_id, report_id, report.to_json())
        _finish(conn, c, "done", None)
    log.info("case %s revision %s: report %s approvable=%s (%d exceptions)", c.case_id, c.revision_id, report_id,
             report.approvable, len(report.exceptions))
    return report_id


def work_one(conn: psycopg.Connection, facts_source: FactsSource, clock: Clock = utc_now) -> bool:
    """Claim and process one validate job on an autocommit connection. Returns False when none is queued."""
    c = claim(conn)
    if c is None:
        return False
    try:
        process(conn, c, facts_source, clock)
    except StaleClaim:
        log.warning("validate job %s: lease lost to another worker; report discarded", c.job_id)
    return True

