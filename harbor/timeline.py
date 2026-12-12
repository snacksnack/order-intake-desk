"""One case's audit timeline (RC1-750, ADR 0029; PRD AP-06): read-only entries from the append-only tables.

What an entry is: one row of one append-only table, as a whitelist of its IDs, actor, time, reason, codes and hashes.
Source content (draft and report bodies, destination responses, filenames, quotes, idempotency keys) is never copied.
An actor appears only where the row records one; a request ID only where the row recorded the server's X-Request-Id.

Order: event timestamp, then source name, then row key. That is deterministic, and it is not causal or commit order:
each timestamp is taken inside the writing transaction, before it commits.

Paging: the first request captures the whole ordered list under one database snapshot (REPEATABLE READ) into
timeline_snapshots, a temporary copy that expires. Later pages read that fixed copy by position, so events recorded
while a client pages never shift, duplicate or drop an entry, and the same cursor always returns the same page. No
database transaction stays open between requests. The copy is bound to the case and scope; every request is
authorized again. It is not an audit record: expired copies are deleted, and an actor keeps at most
MAX_LIVE_SNAPSHOTS (a new capture evicts that actor's oldest, under the actor's advisory lock). A page is read in one
statement, so a copy deleted at any moment is read whole or not found; a cursor whose copy is gone answers 410.

This is an application-enforced log. Ordinary UPDATE, DELETE and TRUNCATE of the source tables are refused while their
triggers are enabled; the runtime role owns the tables and can bypass that (RC1-778). It is not cryptographic proof.
"""

import base64
import binascii
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import psycopg
from psycopg.types.json import Jsonb

from harbor.db import connect

EXPIRED = "This timeline snapshot expired or was replaced by newer ones; start again without a cursor."
ORDER = "event timestamp order, then source and row; not causal or commit order"
DEFAULT_LIMIT = 100
MAX_LIMIT = 500
SNAPSHOT_TTL = timedelta(minutes=15)
MAX_ENTRIES = 10_000          # a snapshot is bounded: a case with more entries is refused, never truncated
MAX_LIVE_SNAPSHOTS = 20       # per actor: a new capture evicts that actor's oldest, so the table stays bounded

# Every table an entry is read from, joins included. Each refuses UPDATE, DELETE and TRUNCATE while its triggers are
# enabled (tests/integration/test_timeline.py checks the catalog and the rows). submission_intents is read only for
# the columns its guard keeps immutable (never status).
READ_TABLES = (
    "deliveries", "extraction_results", "case_events", "revisions", "validation_reports", "validation_exceptions",
    "exception_history_runs", "exception_events", "case_links", "case_link_decisions", "approvals",
    "approval_requests", "submission_intents", "submission_attempts", "submission_attempt_outcomes",
    "submission_lookups", "submission_lookup_outcomes", "submission_conflicts", "submission_resumes",
    "approval_invalidations", "case_reopenings", "case_rejections", "artifact_access", "revalidation_requests",
    "dispatch_pause_holds", "dispatch_control_events", "conflict_verify_episodes", "submission_conflict_resolutions",
    "submission_conflict_resolution_items", "submission_resolution_evidence", "dataset_fence_holds", "dataset_events",
    "dataset_requests", "dataset_seed_calls", "dataset_seed_answers", "dataset_seedings", "harbor_restores",
    "harbor_restore_suspects",
)

# case_events.ref keys that hold IDs or codes. Anything else (nested evidence, free-form detail) is left out.
REF_KEYS = (
    "job_id", "fencing_token", "extraction_result_id", "intent_id", "approval_id", "attempt_id", "rejection_id",
    "resume_id", "reopening_id", "decision_id", "decision", "link_id", "logical_case_id", "promoted_case_id",
    "revision", "order_id", "confirmed_by", "rejected_by", "trigger", "codes", "reasons", "remote_outcome",
    "intent_status", "hold_reason", "cancelled_jobs", "released_role", "dispatched", "dispatch_paused",
    "resolution_id", "conflict_ids", "dataset_retired", "dataset_epoch",
)


class TimelineRefused(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message = status, code, message


def _iso(t: datetime | None) -> str | None:
    return None if t is None else t.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _h(v: str | None) -> str | None:
    return None if v is None else v.strip()


def _scalars(v):
    """A scalar, or a list of scalars; anything nested is dropped."""
    if v is None or isinstance(v, str | int | float | bool):
        return v
    if isinstance(v, list) and all(x is None or isinstance(x, str | int | float | bool) for x in v):
        return v
    return None


def _clean(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


@dataclass(frozen=True)
class Source:
    name: str      # the entry ID prefix
    table: str     # where the row lives (the append-only checks use it)
    key: str       # the row's key column
    sql: str       # rows for one case: %(case)s, %(scope)s; must select `at` and `row_key`
    build: object  # row -> (kind, actor, reason, refs, hashes, request_id, detail)


def _delivery(r):
    kind = "intake.delivered" if r["kind"] == "first" else "intake.repeat_delivered"
    return kind, r["submitted_by"], None, {}, {"artifact_sha256": _h(r["artifact_sha256"])}, r["request_id"], \
        {"channel": r["channel"]}


def _extraction(r):
    return "processing.extracted", None, r["hold_reason"], \
        {"job_id": r["job_id"], "fencing_token": r["fencing_token"], "extraction_result_id": r["row_key"]}, \
        {"input_hash": _h(r["input_hash"])}, None, \
        {"status": r["status"], "model": r["model"], "effort": r["effort"], "prompt_version": r["prompt_version"],
         "schema_version": r["schema_version"], "parser_version": r["parser_version"],
         "values_checked": r["values_checked"], "exceptions": r["exceptions"]}


def _case_event(r):
    ref = r["ref"] or {}
    refs = {k: _scalars(ref[k]) for k in REF_KEYS if k in ref}
    return "case.status_changed", r["actor"], r["reason"], refs, {}, None, \
        {"from": r["from_status"], "to": r["to_status"]}


def _revision(r):
    return f"revision.{r['kind']}", r["created_by"], r["reason"], \
        {"revision_id": r["row_key"], "revision": r["number"], "parent_revision_id": r["parent_id"],
         "extraction_result_id": r["extraction_result_id"], "link_decision_id": r["link_decision_id"],
         "reopening_id": r["reopening_id"]}, {"payload_sha256": _h(r["payload_sha256"])}, None, {}


def _report(r):
    return "validation.reported", r["created_by"], None, \
        {"report_id": r["row_key"], "revision_id": r["revision_id"], "revision": r["number"]}, \
        {"report_sha256": _h(r["report_sha256"])}, None, \
        {"complete": r["complete"], "approvable": r["approvable"], "ruleset_version": r["ruleset_version"],
         "reference_version": r["reference_version"], "facts_observed_at": _iso(r["facts_observed_at"]),
         "validated_at": _iso(r["validated_at"]), "blocking": r["blocking"], "warnings": r["warnings"],
         "trigger": r["trigger"]}


def _exception(r):
    return f"exception.{r['event']}", r["actor"], r["reason"], \
        {"report_id": r["report_id"], "caused_by_revision_id": r["caused_by_revision_id"]}, {}, None, \
        {"exception_key": r["exception_key"], "code": r["code"], "rule": r["rule"], "line": r["line"],
         "field": r["field"], "cause": r["cause"]}


def _link(r):
    return "link.recorded", r["created_by"], None, \
        {"link_id": r["row_key"], "case_id": str(r["case_id"]), "logical_case_id": str(r["logical_case_id"]),
         "case_revision_id": r["case_revision_id"], "logical_revision_id": r["logical_revision_id"],
         "confirms_decision_id": r["confirms_decision_id"]}, {}, None, \
        {"link_kind": r["kind"], "role": r["role"]}


def _decision(r):
    return "link.decided", r["actor"], r["reason"], \
        {"decision_id": r["row_key"], "link_id": r["link_id"], "case_id": str(r["case_id"]),
         "logical_case_id": str(r["logical_case_id"]), "case_revision_id": r["case_revision_id"],
         "logical_revision_id": r["logical_revision_id"]}, {}, r["request_id"], \
        {"decision": r["decision"], "role": r["role"]}


def _approval(r):
    return "approval.recorded", r["approved_by"], None, \
        {"approval_id": str(r["row_key"]), "revision_id": r["revision_id"], "revision": r["revision_number"],
         "report_id": r["report_id"]}, \
        {"revision_sha256": _h(r["revision_sha256"]), "report_sha256": _h(r["report_sha256"]),
         "business_sha256": _h(r["business_sha256"]), "command_sha256": _h(r["command_sha256"])}, r["request_id"], \
        {"ruleset_version": r["ruleset_version"], "facts_observed_at": _iso(r["facts_observed_at"]),
         "facts_age_seconds": float(r["facts_age_seconds"])}


def _reconfirmation(r):
    return "approval.confirmed_existing", r["actor"], None, \
        {"approval_id": str(r["approval_id"]), "intent_id": str(r["intent_id"])}, {}, r["request_id"], {}


def _intent(r):
    return "submission.intent_created", None, None, \
        {"intent_id": str(r["row_key"]), "approval_id": str(r["approval_id"]), "external_ref": r["external_ref"]}, \
        {"business_sha256": _h(r["business_sha256"]), "command_sha256": _h(r["command_sha256"])}, None, \
        {"dataset": r["dataset"], "external_ref_version": r["external_ref_version"]}


def _attempt(r):
    # Authorized and committed before the HTTP call: not proof that a request was sent or reached the destination.
    return "submission.dispatch_authorized", None, None, \
        {"attempt_id": r["row_key"], "intent_id": str(r["intent_id"]), "job_id": r["job_id"],
         "fencing_token": r["fencing_token"]}, {"body_sha256": _h(r["body_sha256"])}, None, \
        {"attempt_no": r["attempt_no"]}


def _attempt_outcome(r):
    return "submission.dispatch_outcome", None, r["classification"], \
        {"attempt_id": r["row_key"], "intent_id": str(r["intent_id"]), "order_id": r["order_id"]}, \
        {"checked_sha256": _h(r["checked_sha256"])}, None, \
        {"classification": r["classification"], "http_status": r["http_status"], "replayed": r["replayed"],
         "retry_after": None if r["retry_after"] is None else float(r["retry_after"]),
         "retry_after_problem": r["retry_after_problem"], "retry_until": _iso(r["retry_until"]),
         "verified": r["verified"], "applied": r["applied"], "receipt_problems": r["receipt_problems"]}


def _lookup(r):
    return "reconcile.lookup_authorized", None, None, \
        {"lookup_id": r["row_key"], "intent_id": str(r["intent_id"]), "job_id": r["job_id"],
         "fencing_token": r["fencing_token"], "external_ref": r["external_ref"]}, \
        {"checked_sha256": _h(r["checked_sha256"])}, None, \
        {"dataset": r["dataset"], "window_started_at": _iso(r["window_started_at"])}


def _lookup_outcome(r):
    return "reconcile.lookup_outcome", None, r["classification"], \
        {"lookup_id": r["row_key"], "intent_id": str(r["intent_id"]), "order_id": r["order_id"]}, {}, None, \
        {"classification": r["classification"], "http_status": r["http_status"], "verified": r["verified"],
         "applied": r["applied"]}


def _conflict(r):
    ev = r["evidence"] or {}
    return "reconcile.conflict_recorded", r["detected_by"], None, \
        {"conflict_id": r["row_key"], "intent_id": str(r["intent_id"]), "trigger": r["trigger_ref"],
         "outcome_ids": _scalars(ev.get("outcomes")), "lookup_ids": _scalars(ev.get("lookups"))}, {}, None, \
        {"codes": _scalars(r["codes"]), "intent_status": r["intent_status"]}


def _resume(r):
    return "submission.resumed", r["actor"], r["reason"], \
        {"resume_id": r["row_key"], "intent_id": str(r["intent_id"]), "job_id": r["job_id"],
         "held_token": r["held_token"]}, {}, None, \
        {"hold_reason": r["hold_reason"], "from": r["case_from"], "to": r["case_to"],
         "not_before": _iso(r["not_before"])}


def _invalidation(r):
    return "approval.invalidated", r["invalidated_by"], None, \
        {"approval_id": str(r["row_key"]), "intent_id": str(r["intent_id"]),
         "rejected_attempt_id": r["rejected_attempt_id"], "blocking_conflict_ids": _scalars(r["blocking_conflicts"])}, \
        {}, None, {"reasons": _scalars(r["reasons"]), "reopen": r["reopen"]}


def _reopening(r):
    return "case.reopened", r["reopened_by"], None, \
        {"reopening_id": r["row_key"], "intent_id": str(r["intent_id"]), "approval_id": str(r["approval_id"]),
         "rejected_attempt_id": r["rejected_attempt_id"], "from_revision_id": r["from_revision_id"]}, {}, None, {}


def _rejection(r):
    return "case.rejected", r["actor"], r["reason"], \
        {"rejection_id": r["row_key"], "revision_id": r["revision_id"], "reopening_id": r["reopening_id"],
         "carry_forward_revision_id": r["carry_forward_revision_id"]}, {}, r["request_id"], \
        {"from": r["from_status"]}


def _access(r):
    # A URL was issued and recorded. It does not show that anyone opened the original.
    return "original.link_issued", r["actor"], None, \
        {"source_case_id": str(r["source_case_id"]), "position": r["position"],
         "inherited_source_id": r["inherited_source_id"]}, {"artifact_sha256": _h(r["artifact_sha256"])}, \
        r["request_id"], {"via": r["via"], "signed_at": _iso(r["signed_at"]), "expires_at": _iso(r["expires_at"])}


def _revalidation(r):
    return "validation.requested", r["actor"], None, \
        {"revision_id": r["revision_id"], "revision": r["number"], "job_id": r["job_id"]}, {}, r["request_id"], \
        {"outcome": r["outcome"]}


def _pause_hold(r):
    # A claim the pause stopped before it authorized a POST. It is not a statement about requests already sent.
    return "submission.dispatch_withheld", "service:submit", None, \
        {"pause_event_id": r["pause_event_id"], "intent_id": str(r["intent_id"]), "job_id": r["job_id"],
         "fencing_token": r["fencing_token"]}, {}, None, \
        {"disposition": r["disposition"], "intent_status": r["intent_status"], "not_before": _iso(r["not_before"]),
         "window_started_at": _iso(r["window_started_at"])}


def _dispatch_control(r):
    # A scope-wide event, shown on a case only when a claim of that case was withheld under it (the pause) or it
    # ended such a pause (the resume).
    return f"dispatch.{'paused' if r['action'] == 'pause' else 'resumed'}", r["actor"], r["reason"], \
        {"event_id": r["row_key"], "follows": r["follows"]}, {}, r["request_id"], {"seq": r["seq"]}


def _fence_hold(r):
    # A claim a dataset reset stopped before it authorized a POST (RC1-774). Not a statement about requests sent.
    return "submission.dataset_fenced", "service:submit", None, \
        {"dataset_event_id": r["event_id"], "intent_id": str(r["intent_id"]), "job_id": r["job_id"],
         "fencing_token": r["fencing_token"]}, {}, None, \
        {"dataset_epoch": r["dataset_epoch"], "disposition": r["disposition"], "intent_status": r["intent_status"],
         "not_before": _iso(r["not_before"]), "window_started_at": _iso(r["window_started_at"])}


def _dataset_event(r):
    # A database-wide bind or reset (ADR 0031 section 12), shown on the cases of the epoch it opened or retired. Its
    # seeding calls and the seeding row that opened the epoch for approval are details of the event.
    kind = "dataset.bound" if r["kind"] == "bind" else "dataset.reset"
    return kind, r["actor"], r["reason"], {"event_id": r["row_key"], "follows": r["follows"]}, {}, r["request_id"], \
        {"seq": r["seq"], "epoch": r["epoch"], "case_epoch": r["relation"], "dataset": r["dataset"],
         "seed_calls": r["seed_calls"], "seed_answers": r["seed_answers"], "seeded_at": _iso(r["seeded_at"])}


def _restore(r):
    # A restore of Harbor's database listed this case's intent as in flight (RC1-784, ADR 0035). Everything the case
    # recorded between the backup and the restore is gone; the destination decides what happened.
    return "restore.recorded", r["actor"], r["reason"], \
        {"restore_id": r["restore_id"], "intent_id": str(r["intent_id"]), "job_id": r["job_id"]}, {}, None, \
        {"backup_label": r["backup_label"], "backup_taken_at": _iso(r["backup_taken_at"]), "method": r["method"],
         "intent_status": r["intent_status"], "case_status": r["case_status"]}


def _episode(r):
    # A verification budget opened by a person: lookups only. Its lookups appear as reconcile.lookup_* entries.
    kind = "reconcile.verification_opened" if r["opened_reason"] == "new" else "reconcile.verification_renewed"
    return kind, r["actor"], r["reason"], \
        {"episode_id": r["row_key"], "intent_id": str(r["intent_id"]), "previous_episode_id": r["previous_id"]}, \
        {}, r["request_id"], {"seq": r["seq"]}


def _resolution(r):
    # A created outcome proven by a fresh verified lookup. Answers it set aside stay in the record unchanged.
    return "reconcile.conflict_resolved", r["actor"], r["reason"], \
        {"resolution_id": r["row_key"], "intent_id": str(r["intent_id"]), "episode_id": r["episode_id"],
         "proof_lookup_id": r["proof_lookup_id"], "order_id": r["order_id"],
         "conflict_ids": _scalars(r["conflict_ids"])}, {}, r["request_id"], \
        {"outcome": r["outcome"], "edge": r["edge"], "intent_from": r["intent_from"], "case_from": r["case_from"],
         "case_to": r["case_to"], "corroborating": r["corroborating"], "set_aside": r["set_aside"]}


_INTENTS = "JOIN submission_intents i ON i.id = {t}.intent_id AND i.case_id = %(case)s"
# Rows that name two cases (links, decisions) appear on both; both must be in the caller's scope.
_BOTH_IN_SCOPE = ("JOIN cases ca ON ca.id = {t}.case_id AND ca.scope = %(scope)s "
                  "JOIN cases cb ON cb.id = {t}.logical_case_id AND cb.scope = %(scope)s")

SOURCES = (
    Source("delivery", "deliveries", "id",
           "SELECT id AS row_key, received_at AS at, kind, channel, submitted_by, artifact_sha256, request_id "
           "FROM deliveries WHERE case_id = %(case)s", _delivery),
    Source("extraction_result", "extraction_results", "id",
           "SELECT id AS row_key, created_at AS at, job_id, fencing_token, status, hold_reason, model, effort, "
           "prompt_version, schema_version, parser_version, input_hash, values_checked, "
           "jsonb_array_length(exceptions) AS exceptions FROM extraction_results WHERE case_id = %(case)s",
           _extraction),
    Source("case_event", "case_events", "id",
           "SELECT id AS row_key, created_at AS at, from_status, to_status, actor, reason, ref "
           "FROM case_events WHERE case_id = %(case)s", _case_event),
    Source("revision", "revisions", "id",
           "SELECT id AS row_key, created_at AS at, number, parent_id, kind, payload_sha256, created_by, reason, "
           "extraction_result_id, link_decision_id, reopening_id FROM revisions WHERE case_id = %(case)s", _revision),
    Source("validation_report", "validation_reports", "id",
           "SELECT v.id AS row_key, v.created_at AS at, v.revision_id, r.number, v.ruleset_version, "
           "v.reference_version, v.facts_observed_at, v.validated_at, v.complete, v.approvable, v.report_sha256, "
           "v.created_by, h.trigger, "
           "(SELECT count(*) FROM validation_exceptions e WHERE e.report_id = v.id AND e.severity = 'blocking') "
           "AS blocking, "
           "(SELECT count(*) FROM validation_exceptions e WHERE e.report_id = v.id AND e.severity = 'warning') "
           "AS warnings "
           "FROM validation_reports v JOIN revisions r ON r.id = v.revision_id "
           "LEFT JOIN exception_history_runs h ON h.report_id = v.id WHERE v.case_id = %(case)s", _report),
    Source("exception_event", "exception_events", "id",
           "SELECT id AS row_key, created_at AS at, report_id, exception_key, event, code, rule, line, field, cause, "
           "caused_by_revision_id, actor, reason FROM exception_events WHERE case_id = %(case)s", _exception),
    Source("link", "case_links", "id",
           "SELECT l.id AS row_key, l.created_at AS at, l.case_id, l.logical_case_id, l.kind, l.case_revision_id, "
           "l.logical_revision_id, l.created_by, l.confirms_decision_id, "
           "CASE WHEN l.case_id = %(case)s THEN 'secondary' ELSE 'logical' END AS role "
           f"FROM case_links l {_BOTH_IN_SCOPE.format(t='l')} "
           "WHERE (l.case_id = %(case)s OR l.logical_case_id = %(case)s)", _link),
    Source("link_decision", "case_link_decisions", "id",
           "SELECT d.id AS row_key, d.created_at AS at, d.link_id, d.case_id, d.logical_case_id, d.decision, "
           "d.actor, d.reason, d.request_id, d.case_revision_id, d.logical_revision_id, "
           "CASE WHEN d.case_id = %(case)s THEN 'secondary' ELSE 'logical' END AS role "
           f"FROM case_link_decisions d {_BOTH_IN_SCOPE.format(t='d')} "
           "WHERE (d.case_id = %(case)s OR d.logical_case_id = %(case)s)", _decision),
    Source("approval", "approvals", "id",
           "SELECT id AS row_key, approved_at AS at, revision_id, revision_number, revision_sha256, report_id, "
           "report_sha256, business_sha256, command_sha256, ruleset_version, facts_observed_at, facts_age_seconds, "
           "approved_by, request_id FROM approvals WHERE case_id = %(case)s", _approval),
    Source("approval_request", "approval_requests", "actor, client_request_id",
           "SELECT actor || ':' || client_request_id AS row_key, created_at AS at, actor, approval_id, intent_id, "
           "request_id FROM approval_requests WHERE case_id = %(case)s AND outcome = 'confirmed_existing'",
           _reconfirmation),
    Source("intent", "submission_intents", "id",
           "SELECT id AS row_key, created_at AS at, approval_id, external_ref, external_ref_version, dataset, "
           "business_sha256, command_sha256 FROM submission_intents WHERE case_id = %(case)s", _intent),
    Source("attempt", "submission_attempts", "id",
           "SELECT a.id AS row_key, a.started_at AS at, a.intent_id, a.attempt_no, a.job_id, a.fencing_token, "
           f"a.body_sha256 FROM submission_attempts a {_INTENTS.format(t='a')}", _attempt),
    Source("attempt_outcome", "submission_attempt_outcomes", "attempt_id",
           "SELECT o.attempt_id AS row_key, o.finished_at AS at, a.intent_id, o.classification, o.http_status, "
           "o.replayed, o.retry_after, o.retry_after_problem, o.retry_until, o.verified, o.order_id, o.applied, "
           "o.checked_sha256, jsonb_array_length(o.receipt_problems) AS receipt_problems "
           "FROM submission_attempt_outcomes o JOIN submission_attempts a ON a.id = o.attempt_id "
           f"{_INTENTS.format(t='a')}", _attempt_outcome),
    Source("lookup", "submission_lookups", "id",
           "SELECT l.id AS row_key, l.authorized_at AS at, l.intent_id, l.job_id, l.fencing_token, "
           "l.window_started_at, l.dataset, l.external_ref, l.checked_sha256 "
           f"FROM submission_lookups l {_INTENTS.format(t='l')}", _lookup),
    Source("lookup_outcome", "submission_lookup_outcomes", "lookup_id",
           "SELECT o.lookup_id AS row_key, o.finished_at AS at, l.intent_id, o.classification, o.http_status, "
           "o.verified, o.order_id, o.applied FROM submission_lookup_outcomes o "
           f"JOIN submission_lookups l ON l.id = o.lookup_id {_INTENTS.format(t='l')}", _lookup_outcome),
    Source("conflict", "submission_conflicts", "id",
           "SELECT id AS row_key, created_at AS at, intent_id, intent_status, codes, evidence, trigger_ref, "
           "detected_by FROM submission_conflicts WHERE case_id = %(case)s", _conflict),
    Source("resume", "submission_resumes", "id",
           "SELECT r.id AS row_key, r.created_at AS at, r.intent_id, r.job_id, r.held_token, r.actor, r.reason, "
           f"r.hold_reason, r.case_from, r.case_to, r.not_before FROM submission_resumes r {_INTENTS.format(t='r')}",
           _resume),
    Source("invalidation", "approval_invalidations", "approval_id",
           "SELECT approval_id AS row_key, invalidated_at AS at, intent_id, rejected_attempt_id, reasons, reopen, "
           "blocking_conflicts, invalidated_by FROM approval_invalidations WHERE case_id = %(case)s", _invalidation),
    Source("reopening", "case_reopenings", "id",
           "SELECT id AS row_key, created_at AS at, intent_id, approval_id, rejected_attempt_id, from_revision_id, "
           "reopened_by FROM case_reopenings WHERE case_id = %(case)s", _reopening),
    Source("rejection", "case_rejections", "id",
           "SELECT id AS row_key, created_at AS at, from_status, revision_id, reason, actor, request_id, "
           "reopening_id, carry_forward_revision_id FROM case_rejections WHERE case_id = %(case)s", _rejection),
    Source("artifact_access", "artifact_access", "id",
           "SELECT id AS row_key, created_at AS at, actor, artifact_sha256, via, source_case_id, position, "
           "inherited_source_id, signed_at, expires_at, request_id FROM artifact_access WHERE case_id = %(case)s",
           _access),
    Source("pause_hold", "dispatch_pause_holds", "id",
           "SELECT id AS row_key, created_at AS at, job_id, fencing_token, window_started_at, intent_id, "
           "pause_event_id, disposition, intent_status, not_before FROM dispatch_pause_holds "
           "WHERE case_id = %(case)s AND scope = %(scope)s", _pause_hold),
    Source("dispatch_control", "dispatch_control_events", "id",
           "SELECT e.id AS row_key, e.created_at AS at, e.seq, e.action, e.follows, e.actor, e.reason, e.request_id "
           "FROM dispatch_control_events e WHERE e.scope = %(scope)s AND EXISTS (SELECT 1 FROM dispatch_pause_holds h "
           "WHERE h.case_id = %(case)s AND h.scope = %(scope)s "
           "AND (h.pause_event_id = e.id OR (e.action = 'resume' AND h.pause_event_id = e.follows)))",
           _dispatch_control),
    Source("dataset_fence_hold", "dataset_fence_holds", "id",
           "SELECT id AS row_key, created_at AS at, job_id, fencing_token, window_started_at, intent_id, event_id, "
           "dataset_epoch, disposition, intent_status, not_before FROM dataset_fence_holds "
           "WHERE case_id = %(case)s AND scope = %(scope)s", _fence_hold),
    Source("dataset_event", "dataset_events", "id",
           "SELECT e.id AS row_key, e.created_at AS at, e.seq, e.kind, e.epoch, e.follows, e.dataset, q.actor, "
           "q.reason, q.request_id, CASE WHEN e.epoch = c.dataset_epoch THEN 'opened' ELSE 'retired' END AS relation, "
           "(SELECT count(*) FROM dataset_seed_calls k WHERE k.event_id = e.id) AS seed_calls, "
           "(SELECT count(*) FROM dataset_seed_answers a WHERE a.event_id = e.id) AS seed_answers, "
           "(SELECT s.created_at FROM dataset_seedings s WHERE s.event_id = e.id) AS seeded_at "
           "FROM cases c JOIN dataset_events e ON e.epoch = c.dataset_epoch OR e.follows_epoch = c.dataset_epoch "
           "JOIN dataset_requests q ON q.id = e.request "
           "WHERE c.id = %(case)s AND c.scope = %(scope)s AND e.scope = %(scope)s", _dataset_event),
    Source("restore", "harbor_restore_suspects", "restore_id, intent_id",
           "SELECT s.restore_id::text || ':' || s.intent_id::text AS row_key, r.restored_at AS at, s.restore_id, "
           "s.intent_id, s.job_id, s.intent_status, s.case_status, r.backup_label, r.backup_taken_at, r.method, "
           "r.actor, r.reason FROM harbor_restore_suspects s JOIN harbor_restores r ON r.id = s.restore_id "
           "WHERE s.case_id = %(case)s AND s.scope = %(scope)s", _restore),
    Source("verification_episode", "conflict_verify_episodes", "id",
           "SELECT id AS row_key, created_at AS at, seq, previous_id, intent_id, opened_reason, actor, reason, "
           "request_id FROM conflict_verify_episodes WHERE case_id = %(case)s AND scope = %(scope)s", _episode),
    Source("conflict_resolution", "submission_conflict_resolutions", "id",
           "SELECT r.id AS row_key, r.created_at AS at, r.intent_id, r.episode_id, r.proof_lookup_id, r.order_id, "
           "r.outcome, r.edge, r.intent_from, r.case_from, r.case_to, r.actor, r.reason, r.request_id, "
           "ARRAY(SELECT i.conflict_id FROM submission_conflict_resolution_items i WHERE i.resolution_id = r.id "
           "      ORDER BY i.conflict_id) AS conflict_ids, "
           "(SELECT count(*) FROM submission_resolution_evidence e WHERE e.resolution_id = r.id "
           " AND e.role = 'corroborates') AS corroborating, "
           "(SELECT count(*) FROM submission_resolution_evidence e WHERE e.resolution_id = r.id "
           " AND e.role = 'set_aside') AS set_aside "
           "FROM submission_conflict_resolutions r WHERE r.case_id = %(case)s AND r.scope = %(scope)s", _resolution),
    Source("revalidation_request", "revalidation_requests", "id",
           "SELECT q.id AS row_key, q.created_at AS at, q.revision_id, r.number, q.job_id, q.outcome, q.actor, "
           "q.request_id FROM revalidation_requests q JOIN revisions r ON r.id = q.revision_id "
           "WHERE q.case_id = %(case)s", _revalidation),
)


def _row_order(key) -> tuple:
    return (0, key, "") if isinstance(key, int) else (1, 0, str(key))


def sort_key(at: datetime, source: str, key) -> tuple:
    """Event timestamp, then source name, then row key (numbers numerically, then text)."""
    return (at, source, _row_order(key))


def collect(conn: psycopg.Connection, case_id: str, scope: str) -> list[dict]:
    """Every entry of one case, ordered. Run inside one snapshot so the sources agree with each other."""
    rows = []
    for src in SOURCES:
        for r in conn.execute(src.sql, {"case": case_id, "scope": scope}).fetchall():
            kind, actor, reason, refs, hashes, request_id, detail = src.build(r)
            key = r["row_key"]
            entry = {"id": f"{src.name}:{key}", "source": src.name, "kind": kind, "at": _iso(r["at"]),
                     "actor": actor, "reason": reason, "refs": _clean(refs), "hashes": _clean(hashes),
                     "request_id": request_id, "detail": _clean(detail)}
            rows.append((sort_key(r["at"], src.name, key if isinstance(key, int) else str(key)), entry))
    rows.sort(key=lambda x: x[0])
    return [e for _, e in rows]


# --- cursors and snapshots --------------------------------------------------------------------------------------------

def _encode(snapshot_id: str, position: int, limit: int) -> str:
    raw = json.dumps({"v": 1, "s": snapshot_id, "p": position, "n": limit}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode(cursor: str) -> tuple[str, int, int]:
    bad = TimelineRefused(400, "INVALID_CURSOR", "The cursor is not one this timeline issued.")
    try:
        raw = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if not isinstance(raw, dict) or raw.get("v") != 1:
            raise bad
        sid, pos, n = str(uuid.UUID(raw["s"])), raw["p"], raw["n"]
    except (ValueError, KeyError, TypeError, AttributeError, binascii.Error, UnicodeDecodeError) as err:
        raise bad from err
    if type(pos) is not int or type(n) is not int or pos < 0 or not 1 <= n <= MAX_LIMIT:
        raise bad
    return sid, pos, n


def _case_scope(conn: psycopg.Connection, case_id: str, scope: str) -> None:
    row = conn.execute("SELECT scope FROM cases WHERE id = %s", (case_id,)).fetchone()
    if row is None or row["scope"] != scope:
        raise TimelineRefused(404, "NOT_FOUND", "No such case.")


_LOCK_NAMESPACE = 7500001   # pg_advisory_xact_lock(namespace, hashtext(actor)): one publisher per actor at a time


def _capture(database_url: str, case_id: str, scope: str, actor: str) -> str:
    """Write one snapshot of the case's timeline; returns its id.

    Reading and publishing are two transactions. The read is REPEATABLE READ and read-only, so every source agrees
    and no lock is held while it runs. Publishing takes the actor's advisory lock first, then evicts and inserts in
    READ COMMITTED: each statement after the lock sees every earlier publisher's commit, so concurrent captures by one
    actor never leave more than MAX_LIVE_SNAPSHOTS."""
    with connect(database_url) as conn:
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        conn.read_only = True
        with conn.transaction():
            # The first statement fixes the snapshot every read below sees; captured_at is taken by it.
            captured_at = conn.execute("SELECT clock_timestamp() AS t").fetchone()["t"]
            _case_scope(conn, case_id, scope)
            entries = collect(conn, case_id, scope)
        if len(entries) > MAX_ENTRIES:
            raise TimelineRefused(422, "TIMELINE_TOO_LARGE", f"This case has more than {MAX_ENTRIES} timeline entries.")
        conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        conn.read_only = False
        sid = str(uuid.uuid4())
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (_LOCK_NAMESPACE, actor))
            # These copies are not audit records: expired ones go, and the actor's oldest beyond the cap.
            conn.execute("DELETE FROM timeline_snapshots WHERE expires_at <= now()")
            conn.execute("DELETE FROM timeline_snapshots WHERE captured_by = %s AND id NOT IN (SELECT id FROM "
                         "timeline_snapshots WHERE captured_by = %s ORDER BY captured_at DESC, id LIMIT %s)",
                         (actor, actor, MAX_LIVE_SNAPSHOTS - 1))
            conn.execute("INSERT INTO timeline_snapshots (id, case_id, scope, captured_by, captured_at, expires_at, "
                         "entry_count) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                         (sid, case_id, scope, actor, captured_at, captured_at + SNAPSHOT_TTL, len(entries)))
            with conn.cursor() as cur:
                cur.executemany("INSERT INTO timeline_snapshot_entries (snapshot_id, position, entry) "
                                "VALUES (%s, %s, %s)", [(sid, i, Jsonb(e)) for i, e in enumerate(entries)])
    return sid


# The snapshot's metadata and one page of its entries in one statement, so both come from one database snapshot: a
# copy deleted (expired or evicted) at any moment is either read whole or not found. Never half.
_READ = ("SELECT s.id::text AS id, s.case_id::text AS case_id, s.scope, s.captured_at, s.expires_at, s.entry_count, "
         "s.expires_at <= now() AS expired, "
         "coalesce((SELECT jsonb_agg(e.entry ORDER BY e.position) FROM (SELECT entry, position "
         "FROM timeline_snapshot_entries WHERE snapshot_id = s.id AND position >= %(pos)s "
         "ORDER BY position LIMIT %(n)s) e), '[]'::jsonb) AS entries "
         "FROM timeline_snapshots s WHERE s.id = %(sid)s")


def _noop(point: str) -> None:
    pass


def page(database_url: str, case_id: str, *, scope: str, actor: str, cursor: str | None = None,
         limit: int | None = None, hook=_noop) -> dict:
    """One page of the case's timeline. Without a cursor: capture a snapshot and return its first page. The first
    page and every later page are read the same way, through _READ. `hook` lets tests act before that read."""
    if limit is not None and not 1 <= limit <= MAX_LIMIT:
        raise TimelineRefused(400, "INVALID_LIMIT", f"limit is 1..{MAX_LIMIT}.")
    if cursor is None:
        n = limit or DEFAULT_LIMIT
        sid, position = _capture(database_url, case_id, scope, actor), 0
    else:
        sid, position, n = _decode(cursor)
        if limit is not None and limit != n:
            raise TimelineRefused(400, "INVALID_LIMIT", "A cursor keeps the page size it was issued with.")
    with connect(database_url) as conn:
        _case_scope(conn, case_id, scope)            # authorized again on every request
        hook("before_read")
        snap = conn.execute(_READ, {"sid": sid, "pos": position, "n": n}).fetchone()
    if snap is None or snap["expired"]:
        raise TimelineRefused(410, "CURSOR_EXPIRED", EXPIRED)
    if snap["case_id"] != case_id or snap["scope"] != scope:
        raise TimelineRefused(400, "INVALID_CURSOR", "The cursor belongs to another timeline.")
    if position > snap["entry_count"]:
        raise TimelineRefused(400, "INVALID_CURSOR", "The cursor is past the end of its snapshot.")
    entries = snap["entries"]
    if len(entries) != min(n, snap["entry_count"] - position):
        # Cannot happen with one statement over rows deleted together; refused rather than returned short.
        raise TimelineRefused(410, "CURSOR_EXPIRED", EXPIRED)
    end = position + len(entries)
    return {
        "case_id": case_id,
        "order": ORDER,
        "snapshot": {"captured_at": _iso(snap["captured_at"]), "expires_at": _iso(snap["expires_at"]),
                     "entries": snap["entry_count"]},
        "entries": entries,
        "next_cursor": _encode(snap["id"], end, n) if end < snap["entry_count"] else None,
    }
