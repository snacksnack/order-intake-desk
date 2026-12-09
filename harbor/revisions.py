"""Immutable draft revisions (RC1-743, PRD AP-01).

Revision 1 is the extraction draft run through harbor.resolution, written by the worker in the same transaction
as the extraction result. A case-specific selection (a customer or a product chosen with evidence) appends the next
revision; nothing is ever updated in place, and nothing here touches reference data, so a choice made for one case
never becomes a reusable alias (EX-06).

A revision's payload is the complete normalized draft: the extraction draft with its evidence pointers, the sender
addresses used, the selections so far and the resolution. Its SHA-256 is taken over canonical JSON with no
timestamps, so the same inputs always hash the same. Anyone can rebuild a payload's resolution from its draft and
selections with the reference version recorded in rule_versions.
"""

from dataclasses import dataclass
from functools import cache

import psycopg
from psycopg.types.json import Jsonb

from harbor.db import connect
from harbor.hashing import sha256_json
from harbor.identity import reconcile, revision_refusal
from harbor.reference import ReferenceSet, load_reference
from harbor.resolution import RESOLVER_VERSION, Resolution, SelectionRefused, resolve

SERVICE_ACTOR = "service:worker"
REFERENCE_VERSION = "v1"


@cache
def reference(version: str = REFERENCE_VERSION) -> ReferenceSet:
    return load_reference(version)


class RevisionRefused(Exception):
    def __init__(self, status: int, code: str, message: str, current: int | None = None):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message, self.current = status, code, message, current


@dataclass(frozen=True)
class Built:
    payload: dict
    sha256: str
    resolution: Resolution


def build(ref: ReferenceSet, draft: dict, sender_addresses: list[str], selections: list[dict]) -> Built:
    resolution = resolve(ref, draft, sender_addresses, selections)
    payload = {"draft": draft, "sender_addresses": list(sender_addresses), "selections": list(selections),
               "resolution": resolution.to_json()}
    return Built(payload, sha256_json(payload), resolution)


def _rule_versions(ref: ReferenceSet, extraction_versions: dict) -> dict:
    return {"resolver": RESOLVER_VERSION, "reference": ref.version,
            **{f"reference_{k}": v for k, v in sorted(ref.versions.items())}, **extraction_versions}


def _insert(conn: psycopg.Connection, *, case_id: str, number: int, parent_id: int | None, extraction_result_id: int,
            kind: str, built: Built, source_set: dict, rule_versions: dict, actor: str, reason: str | None) -> dict:
    return conn.execute(
        "INSERT INTO revisions (case_id, number, parent_id, extraction_result_id, kind, payload, payload_sha256, "
        "source_set, rule_versions, created_by, reason) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
        "RETURNING id, number, payload_sha256",
        (case_id, number, parent_id, extraction_result_id, kind, Jsonb(built.payload), built.sha256,
         Jsonb(source_set), Jsonb(rule_versions), actor, reason)).fetchone()


_PENDING = "ON CONFLICT (revision_id) WHERE kind = 'validate' AND state IN ('queued', 'running') DO NOTHING"


def enqueue_validation(conn: psycopg.Connection, case_id: str, revision_id: int,
                       requested_by: str | None = None) -> int | None:
    """Queue a validation of one revision (RC1-744, RC1-759): with the revision, inside the transaction that wrote
    it, or on request. At most one is pending per revision. Returns the new job id, or None when one was pending."""
    row = conn.execute(f"INSERT INTO jobs (case_id, kind, revision_id, requested_by) VALUES (%s, 'validate', %s, %s) "
                       f"{_PENDING} RETURNING id", (case_id, revision_id, requested_by)).fetchone()
    return None if row is None else row["id"]


def revalidate(database_url: str, case_id: str, *, expected_revision: int, actor: str) -> dict:
    """Queue a fresh validation of the current revision (RC1-759): new facts, a new report, the draft untouched.
    The caller names the revision it looked at; one that is no longer current is refused (409). If a validation
    of that revision is already pending, that job is returned instead of queuing another."""
    with connect(database_url) as conn, conn.transaction():
        case = conn.execute("SELECT status FROM cases WHERE id = %s FOR NO KEY UPDATE", (case_id,)).fetchone()
        if case is None:
            raise RevisionRefused(404, "NOT_FOUND", "No such case.")
        head = current(conn, case_id)
        if head is None or case["status"] != "draft_ready":
            raise RevisionRefused(409, "NO_DRAFT", "This case has no draft to validate.")
        if head["number"] != expected_revision:
            raise RevisionRefused(409, "STALE_REVISION", f"Revision {expected_revision} is not current.",
                                  current=head["number"])
        job_id = enqueue_validation(conn, case_id, head["id"], actor)
        queued = job_id is not None
        if not queued:
            job_id = conn.execute("SELECT id FROM jobs WHERE revision_id = %s AND kind = 'validate' "
                                  "AND state IN ('queued', 'running')", (head["id"],)).fetchone()["id"]
    return {"job_id": job_id, "revision": head["number"], "queued": queued}


def create_first(conn: psycopg.Connection, *, case_id: str, extraction_result_id: int, draft: dict,
                 extraction_versions: dict, source_set: dict, sender_addresses: list[str] = ()) -> dict:
    """Inside the worker's outcome transaction, after the case row is locked and marked draft_ready: revision 1, the
    resolved draft, its business identity (RC1-745) and, unless it proved to repeat another case, its validation."""
    ref = reference()
    built = build(ref, draft, list(sender_addresses), [])
    row = _insert(conn, case_id=case_id, number=1, parent_id=None, extraction_result_id=extraction_result_id,
                  kind="resolved_draft", built=built, source_set=source_set,
                  rule_versions=_rule_versions(ref, extraction_versions), actor=SERVICE_ACTOR, reason=None)
    _after_revision(conn, case_id, row["id"], built.payload, SERVICE_ACTOR)
    return row


def _after_revision(conn: psycopg.Connection, case_id: str, revision_id: int, payload: dict, actor: str) -> None:
    """Every revision writer calls this in its transaction, holding the case row lock: reconcile the business
    identity, then queue a validation unless the case is now a repeat (it can never be approved, so no ERP reads)."""
    outcome = reconcile(conn, case_id, {"id": revision_id, "payload": payload}, actor)
    if not outcome.repeat:
        enqueue_validation(conn, case_id, revision_id)


def assert_revisable(conn: psycopg.Connection, case_id: str) -> dict:
    """Lock the case row and refuse a revision the freeze forbids (AP-05). Every revision writer, including RC1-746's
    corrections and RC1-761's amendments, starts here."""
    case = conn.execute("SELECT status FROM cases WHERE id = %s FOR NO KEY UPDATE", (case_id,)).fetchone()
    if case is None:
        raise RevisionRefused(404, "NOT_FOUND", "No such case.")
    refusal = revision_refusal(case["status"])
    if refusal is not None:
        raise RevisionRefused(refusal.status, refusal.code, refusal.message)
    return case


def _choice(raw: dict) -> dict:
    """Validate the shape of a selection. Evidence and a reason are required (EX-04: recorded evidence)."""
    kind = raw.get("kind")
    reason, evidence = (str(raw.get(k) or "").strip() for k in ("reason", "evidence"))
    if not reason or not evidence:
        raise RevisionRefused(422, "EVIDENCE_REQUIRED", "A selection needs a reason and supporting evidence.")
    if kind == "customer" and isinstance(raw.get("customer_id"), str):
        return {"kind": "customer", "customer_id": raw["customer_id"], "reason": reason, "evidence": evidence}
    if kind == "product" and isinstance(raw.get("line"), int) and isinstance(raw.get("sku"), str):
        return {"kind": "product", "line": raw["line"], "sku": raw["sku"], "reason": reason, "evidence": evidence}
    raise RevisionRefused(422, "BAD_SELECTION", "Select a customer (customer_id) or a product (line, sku).")


def current(conn: psycopg.Connection, case_id: str) -> dict | None:
    return conn.execute("SELECT id, number, kind, payload, payload_sha256, source_set, rule_versions, "
                        "extraction_result_id, created_by, reason, created_at FROM revisions WHERE case_id = %s "
                        "ORDER BY number DESC LIMIT 1", (case_id,)).fetchone()


def select(database_url: str, case_id: str, *, expected_revision: int, actor: str, selection: dict) -> dict:
    """Append a revision recording one case-specific choice. The caller names the revision it looked at; if that
    is no longer current the write is refused (409) with the current number."""
    choice = _choice(selection)
    with connect(database_url) as conn, conn.transaction():
        assert_revisable(conn, case_id)
        head = current(conn, case_id)
        if head is None:
            raise RevisionRefused(409, "NO_DRAFT", "This case has no draft to revise.")
        if head["number"] != expected_revision:
            raise RevisionRefused(409, "STALE_REVISION", f"Revision {expected_revision} is not current.",
                                  current=head["number"])
        prior = head["payload"]["selections"]
        if choice["kind"] == "customer":
            # Candidates for every line depend on the customer, so earlier product choices are made again.
            kept = []
        else:
            kept = [s for s in prior if not (s["kind"] == "product" and s["line"] == choice["line"])]
        ref = reference(head["rule_versions"]["reference"])
        try:
            built = build(ref, head["payload"]["draft"], head["payload"]["sender_addresses"], [*kept, choice])
        except SelectionRefused as err:
            raise RevisionRefused(422, err.code, str(err)) from err
        versions = {k: v for k, v in head["rule_versions"].items() if not k.startswith(("resolver", "reference"))}
        try:
            row = _insert(conn, case_id=case_id, number=head["number"] + 1, parent_id=head["id"],
                          extraction_result_id=head["extraction_result_id"], kind="selection", built=built,
                          source_set=head["source_set"], rule_versions=_rule_versions(ref, versions), actor=actor,
                          reason=choice["reason"])
        except psycopg.errors.UniqueViolation as err:
            raise RevisionRefused(409, "STALE_REVISION", f"Revision {expected_revision} is not current.") from err
        _after_revision(conn, case_id, row["id"], built.payload, actor)
    return {"number": row["number"], "payload_sha256": row["payload_sha256"].strip(),
            "resolution": built.resolution.to_json()}
