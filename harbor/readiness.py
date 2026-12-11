"""Is the current revision ready to approve? (RC1-746, ADR 0018; PRD 6.2, AP-02, AP-04.)

RC1-747 calls `approval_readiness` inside its approval transaction, with `lock=True`. The order follows the shared
protocol (ADR 0017): the case row FOR NO KEY UPDATE, then the identity keys (`identity.blockers(lock=True)`), and only
then the jobs, the report and the database clock. `clock_timestamp()` is read after the locks, because `now()` is the
transaction's start and goes stale while waiting for a lock.

Refusals, in order: the case is not draft_ready; the revision is not current; the case was reopened after a verified
no-create rejection and its carry-forward is missing, or the current revision was already approved once
(CARRY_FORWARD_REQUIRED, RC1-767); a validation of the current revision is pending (queued or running) or none exists
yet; the latest report is incomplete, not approvable, or under another ruleset; its facts are older than the freshness
limit; identity blockers; a submission conflict open on the PO identity (SUBMISSION_CONFLICT, read under the identity
lock when `lock=True`). A pending revalidation refuses approval even
when an approvable report exists: revalidate takes the same row lock, so no job can slip in after this check.

Authorization and the submission-intent invariants (AP-02, SU-01) are RC1-747's own checks, not this function's.
"""

from dataclasses import dataclass, field

import psycopg

from harbor.datasets import approval_refusal, lock_shared
from harbor.identity import blockers as identity_blockers
from harbor.revisions import pending_reopening, reference
from harbor.validation import RULESET_VERSION


@dataclass
class Readiness:
    ready: bool
    revision: int | None
    report_id: int | None
    revalidating: bool
    refusals: list[dict] = field(default_factory=list)
    checked_at: str | None = None

    def to_json(self) -> dict:
        return {"ready": self.ready, "revision": self.revision, "report_id": self.report_id,
                "revalidating": self.revalidating, "refusals": self.refusals, "checked_at": self.checked_at}


def _refusal(code: str, message: str, **detail) -> dict:
    return {"code": code, "message": message, **({"detail": detail} if detail else {})}


def approval_readiness(conn: psycopg.Connection, case_id: str, expected_revision: int | None = None, *,
                       lock: bool = True) -> Readiness:
    """`lock=True` inside an approval transaction; `lock=False` for a read-only case view (advisory, may race)."""
    case = conn.execute("SELECT status, scope, dataset_epoch FROM cases WHERE id = %s"
                        + (" FOR NO KEY UPDATE" if lock else ""),
                        (case_id,)).fetchone()
    if case is None:
        return Readiness(False, None, None, False, [_refusal("NOT_FOUND", "No such case.")])
    ident = identity_blockers(conn, case_id, lock=lock)
    if lock:   # after the case and identity locks, held to commit (ADR 0031 section 9)
        lock_shared(conn)
    head = conn.execute("SELECT id, number, rule_versions FROM revisions WHERE case_id = %s "
                        "ORDER BY number DESC LIMIT 1", (case_id,)).fetchone()
    pending = head is not None and conn.execute(
        "SELECT 1 FROM jobs WHERE revision_id = %s AND kind = 'validate' AND state IN ('queued', 'running')",
        (head["id"],)).fetchone() is not None
    report = None if head is None else conn.execute(
        "SELECT id, complete, approvable, ruleset_version, facts_observed_at, facts FROM validation_reports "
        "WHERE revision_id = %s ORDER BY id DESC LIMIT 1", (head["id"],)).fetchone()
    now = conn.execute("SELECT clock_timestamp() AS t").fetchone()["t"]
    out = Readiness(False, head["number"] if head else None, report["id"] if report else None, pending,
                    checked_at=now.isoformat())
    refuse = out.refusals.append

    if case["status"] != "draft_ready" or head is None:
        refuse(_refusal("NOT_REVIEWABLE", f"The case is {case['status']}; only a draft ready for review can be "
                                          "approved."))
        return out
    if expected_revision is not None and expected_revision != head["number"]:
        refuse(_refusal("STALE_REVISION", f"Revision {expected_revision} is not current.", current=head["number"]))
        return out
    reopening = pending_reopening(conn, case_id)
    spent = conn.execute("SELECT 1 FROM approvals WHERE revision_id = %s", (head["id"],)).fetchone() is not None
    if reopening is not None or spent:
        refuse(_refusal("CARRY_FORWARD_REQUIRED", "The ERP rejected the order approved from this revision. Carry it "
                                                  "forward as a new revision, citing the rejection, before approving "
                                                  "a replacement.",
                        **({"reopening_id": reopening["id"]} if reopening else {})))
        return out
    if pending or report is None:
        refuse(_refusal("VALIDATION_PENDING", "Revalidating: approval waits for the checks on the current revision."))
    elif not report["complete"] or not report["approvable"] or report["ruleset_version"] != RULESET_VERSION:
        refuse(_refusal("NOT_APPROVABLE", "The latest validation of this revision does not allow approval.",
                        complete=report["complete"], approvable=report["approvable"],
                        ruleset=report["ruleset_version"]))
    else:
        limit = int(reference(head["rule_versions"]["reference"]).profile.model_extra["freshness"]
                    ["max_reference_age_seconds"])
        age = (now - report["facts_observed_at"]).total_seconds()
        if age > limit:
            refuse(_refusal("VALIDATION_STALE", f"The ERP facts are {age:.0f} s old; the limit is {limit} s. "
                                                "Revalidate, then approve.", age_seconds=round(age), limit=limit))
    gate = approval_refusal(conn, scope=case["scope"], epoch=case["dataset_epoch"],
                            facts_dataset=((report or {}).get("facts") or {}).get("detail", {}).get("dataset"))
    # Facts that name no dataset (not read from the ERP) are refused when the order is built, as before.
    facts_dataset = ((report or {}).get("facts") or {}).get("detail", {}).get("dataset")
    if gate is not None and (gate[0] != "DATASET_MISMATCH" or facts_dataset is not None):
        refuse(_refusal(gate[0], gate[1], **gate[2]))
    for b in ident:
        refuse(_refusal(b["code"], b["message"], source="identity", key=b["key"]))
    conflict = submission_conflict(conn, case_id)
    if conflict is not None:
        refuse(_refusal("SUBMISSION_CONFLICT", "The destination's answers about an earlier submission for this "
                                               "customer and PO disagree; that needs attention before anything "
                                               "else is sent.", case_id=str(conflict["case_id"]),
                        conflict_id=conflict["id"]))
    out.ready = not out.refusals
    return out


def submission_conflict(conn: psycopg.Connection, case_id: str) -> dict | None:
    """An audited conflict about any submission of this case's PO identity (RC1-749): the destination may hold an order
    the evidence cannot pin down, so nothing new is approved for it. Resolving one is an operator action (RC1-750).
    Reliable only under the identity lock, which `blockers(lock=True)` took above."""
    ident = conn.execute("SELECT scope, dataset_epoch, customer_id, po_normalized FROM case_identities "
                         "WHERE case_id = %s", (case_id,)).fetchone()
    if ident is None or ident["customer_id"] is None or ident["po_normalized"] is None:
        return None
    return conn.execute("SELECT id, case_id FROM submission_conflicts WHERE scope = %s AND dataset_epoch = %s "
                        "AND customer_id = %s AND po_normalized = %s ORDER BY id LIMIT 1",
                        (ident["scope"], ident["dataset_epoch"], ident["customer_id"],
                         ident["po_normalized"])).fetchone()
