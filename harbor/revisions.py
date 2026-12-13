"""Immutable draft revisions (RC1-743, PRD AP-01).

Revision 1 is the extraction draft run through harbor.resolution, written by the worker in the same transaction
as the extraction result. A case-specific selection (a customer or a product chosen with evidence) appends the next
revision; nothing is ever updated in place, and nothing here touches reference data, so a choice made for one case
never becomes a reusable alias (EX-06).

A revision's payload is the complete normalized draft: the extraction draft with its evidence pointers, the sender
addresses used, the selections so far and the resolution. Its SHA-256 is taken over canonical JSON with no
timestamps, so the same inputs always hash the same. Anyone can rebuild a payload's resolution from its draft and
selections with the reference version recorded in rule_versions.

After a verified no-create rejection reopens a case (RC1-767, ADR 0022), its next revision is a reviewer's explicit
carry-forward of the approved revision: the same business content (and payload hash), a new revision id, the
reviewer, their reason, and a basis citing the rejection (intent, approval, rejected attempt, reason codes). Until it
exists, no correction, revalidation or approval is accepted (CARRY_FORWARD_REQUIRED); the database enforces the same.
"""

from collections.abc import Callable
from dataclasses import dataclass
from functools import cache

import psycopg
from psycopg.types.json import Jsonb

from harbor.corrections import (
    Choices,
    CorrectionRefused,
    apply_batch,
    check_acceptance,
    citable_sources,
    diff,
    order_batch,
    parse_batch,
    verify_evidence,
    with_sources,
)
from harbor.db import connect
from harbor.draft_views import INSTRUCTION, effective_view
from harbor.hashing import sha256_json
from harbor.identity import reconcile, revision_refusal
from harbor.reference import ReferenceSet, load_reference
from harbor.resolution import RESOLVER_VERSION, Resolution, SelectionRefused, pack_unit, resolve

SERVICE_ACTOR = "service:worker"
REFERENCE_VERSION = "v1"


@cache
def reference(version: str = REFERENCE_VERSION) -> ReferenceSet:
    return load_reference(version)


MAX_DIFF_REVISIONS = 50


class RevisionRefused(Exception):
    """`current` is the current revision number on a conflict; `detail` is the rest of the error body: for
    STALE_REVISION the current revision, the revisions written since and a field-level diff (AP-04)."""

    def __init__(self, status: int, code: str, message: str, current: int | None = None, detail: dict | None = None):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message, self.current, self.detail = status, code, message, current, detail


@dataclass(frozen=True)
class Built:
    payload: dict
    sha256: str
    resolution: Resolution


def build(ref: ReferenceSet, draft: dict, sender_addresses: list[str], selections: list[dict],
          corrections: list[dict] = (), acceptances: list[dict] = (), line_edits: list[dict] = (),
          date_cues: dict | None = None, ship_cues: dict | None = None) -> Built:
    """The payload of a revision. `draft` is the extracted draft and is stored unchanged; corrections, price
    acceptances (ADR 0018) and line edits (ADR 0027) sit beside it, and resolution runs on the effective view. The
    keys are present only when non-empty, so a revision without them hashes as before. `date_cues` is the delivery
    timing the extracted document states (ADR 0036), computed once from the parse and carried by every later
    revision; it is absent only on revisions extracted before it existed. `ship_cues` likewise holds where the document
    divides the order across sites (ADR 0039)."""
    payload = {"draft": draft, "sender_addresses": list(sender_addresses), "selections": list(selections)}
    if date_cues is not None:
        payload["date_cues"] = date_cues
    if ship_cues is not None:
        payload["ship_cues"] = ship_cues
    if corrections:
        payload["corrections"] = list(corrections)
    if acceptances:
        payload["acceptances"] = list(acceptances)
    if line_edits:
        payload["line_edits"] = list(line_edits)
    resolution = resolve(ref, effective_view(payload), sender_addresses, selections)
    payload["resolution"] = resolution.to_json()
    return Built(payload, sha256_json(payload), resolution)


def _rule_versions(ref: ReferenceSet, extraction_versions: dict) -> dict:
    return {"resolver": RESOLVER_VERSION, "reference": ref.version,
            **{f"reference_{k}": v for k, v in sorted(ref.versions.items())}, **extraction_versions}


def _insert(conn: psycopg.Connection, *, case_id: str, number: int, parent_id: int | None, extraction_result_id: int,
            kind: str, built: Built, source_set: dict, rule_versions: dict, actor: str, reason: str | None,
            reopening_id: int | None = None, basis: dict | None = None, link_decision_id: int | None = None) -> dict:
    return conn.execute(
        "INSERT INTO revisions (case_id, number, parent_id, extraction_result_id, kind, payload, payload_sha256, "
        "source_set, rule_versions, created_by, reason, reopening_id, basis, link_decision_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id, number, payload_sha256",
        (case_id, number, parent_id, extraction_result_id, kind, Jsonb(built.payload), built.sha256,
         Jsonb(source_set), Jsonb(rule_versions), actor, reason, reopening_id,
         Jsonb(basis) if basis is not None else None, link_decision_id)).fetchone()


_PENDING = "ON CONFLICT (revision_id) WHERE kind = 'validate' AND state IN ('queued', 'running') DO NOTHING"


def enqueue_validation(conn: psycopg.Connection, case_id: str, revision_id: int,
                       requested_by: str | None = None) -> int | None:
    """Queue a validation of one revision (RC1-744, RC1-759): with the revision, inside the transaction that wrote
    it, or on request. At most one is pending per revision. Returns the new job id, or None when one was pending."""
    row = conn.execute(f"INSERT INTO jobs (case_id, kind, revision_id, requested_by) VALUES (%s, 'validate', %s, %s) "
                       f"{_PENDING} RETURNING id", (case_id, revision_id, requested_by)).fetchone()
    return None if row is None else row["id"]


def revalidate(database_url: str, case_id: str, *, expected_revision: int, actor: str,
               request_id: str | None = None) -> dict:
    """Queue a fresh validation of the current revision (RC1-759): new facts, a new report, the draft untouched.
    The caller names the revision it looked at; one that is no longer current is refused (409). If a validation
    of that revision is already pending, that job is returned instead of queuing another.

    An accepted request is recorded in revalidation_requests in this transaction (RC1-750): `queued` names the new
    job, `already_pending` the job that was pending, with no new job. A refused request records nothing."""
    with connect(database_url) as conn, conn.transaction():
        case = conn.execute("SELECT status FROM cases WHERE id = %s FOR NO KEY UPDATE", (case_id,)).fetchone()
        if case is None:
            raise RevisionRefused(404, "NOT_FOUND", "No such case.")
        head = current(conn, case_id)
        if head is None or case["status"] != "draft_ready":
            raise RevisionRefused(409, "NO_DRAFT", "This case has no draft to validate.")
        if head["number"] != expected_revision:
            raise stale(conn, case_id, expected_revision, head)
        _refuse_before_carry_forward(conn, case_id)
        job_id = enqueue_validation(conn, case_id, head["id"], actor)
        queued = job_id is not None
        if not queued:
            job_id = conn.execute("SELECT id FROM jobs WHERE revision_id = %s AND kind = 'validate' "
                                  "AND state IN ('queued', 'running')", (head["id"],)).fetchone()["id"]
        conn.execute("INSERT INTO revalidation_requests (case_id, revision_id, job_id, outcome, actor, request_id) "
                     "VALUES (%s, %s, %s, %s, %s, %s)",
                     (case_id, head["id"], job_id, "queued" if queued else "already_pending", actor, request_id))
    return {"job_id": job_id, "revision": head["number"], "queued": queued}


def create_first(conn: psycopg.Connection, *, case_id: str, extraction_result_id: int, draft: dict,
                 extraction_versions: dict, source_set: dict, sender_addresses: list[str] = (),
                 date_cues: dict | None = None, ship_cues: dict | None = None) -> dict:
    """Inside the worker's outcome transaction, after the case row is locked and marked draft_ready: revision 1, the
    resolved draft, its business identity (RC1-745) and, unless it proved to repeat another case, its validation."""
    ref = reference()
    built = build(ref, draft, list(sender_addresses), [], date_cues=date_cues, ship_cues=ship_cues)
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
    """The shape of a single legacy selection (RC1-743). Evidence and a reason are required (EX-04)."""
    kind = raw.get("kind")
    reason, evidence = (str(raw.get(k) or "").strip() for k in ("reason", "evidence"))
    if not reason or not evidence:
        raise RevisionRefused(422, "EVIDENCE_REQUIRED", "A selection needs a reason and supporting evidence.")
    if kind == "customer" and isinstance(raw.get("customer_id"), str):
        return {"kind": "select_customer", "customer_id": raw["customer_id"], "reason": reason,
                "evidence": [{"note": evidence}]}
    if kind == "product" and isinstance(raw.get("line"), int) and isinstance(raw.get("sku"), str):
        return {"kind": "select_product", "line": raw["line"], "sku": raw["sku"], "reason": reason,
                "evidence": [{"note": evidence}]}
    raise RevisionRefused(422, "BAD_SELECTION", "Select a customer (customer_id) or a product (line, sku).")


def current(conn: psycopg.Connection, case_id: str) -> dict | None:
    return conn.execute("SELECT id, number, kind, payload, payload_sha256, source_set, rule_versions, "
                        "extraction_result_id, created_by, reason, created_at FROM revisions WHERE case_id = %s "
                        "ORDER BY number DESC LIMIT 1", (case_id,)).fetchone()


def _public(rev: dict) -> dict:
    return {"number": rev["number"], "payload_sha256": rev["payload_sha256"].strip(), "kind": rev["kind"],
            "created_by": rev["created_by"], "created_at": rev["created_at"].isoformat(), "reason": rev["reason"]}


def stale(conn: psycopg.Connection, case_id: str, expected: int, head: dict | None = None) -> RevisionRefused:
    """409 STALE_REVISION with what the caller needs to redo its work (AP-04): the current revision, the revisions
    written since the one it looked at, and a field-level diff from that one to the current one, each change
    attributed to the revision that made it."""
    head = head or current(conn, case_id)
    since = conn.execute("SELECT number, kind, payload, payload_sha256, created_by, created_at, reason "
                         "FROM revisions WHERE case_id = %s AND number >= %s ORDER BY number LIMIT %s",
                         (case_id, expected, MAX_DIFF_REVISIONS + 1)).fetchall()
    detail = {"current_revision": _public(head),
              "since": [_public(r) for r in since if r["number"] > expected], "diff": None}
    if since and since[0]["number"] == expected and since[-1]["number"] == head["number"]:
        made_by: dict[str, dict] = {}
        for older, newer in zip(since, since[1:], strict=False):
            for change in diff(older["payload"], newer["payload"]):
                made_by[change["path"]] = {"revision": newer["number"], "actor": newer["created_by"],
                                           "reason": newer["reason"]}
        detail["diff"] = [{**change, "changed_by": made_by.get(change["path"])}
                          for change in diff(since[0]["payload"], head["payload"])]
    return RevisionRefused(409, "STALE_REVISION", f"Revision {expected} is not current.", current=head["number"],
                           detail=detail)


class _LostRace(Exception):
    pass


def _latest_report(conn: psycopg.Connection, revision_id: int) -> dict | None:
    row = conn.execute("SELECT report FROM validation_reports WHERE revision_id = %s ORDER BY id DESC LIMIT 1",
                       (revision_id,)).fetchone()
    return None if row is None else row["report"]


def _check_units(ref: ReferenceSet, built: Built, items: list[dict]) -> None:
    """An instruction may only name a unit the line's product defines (EX-06). A transcription records what the
    document says, so its unit is left for the rules to judge."""
    res_lines = {ln.line: ln for ln in built.resolution.lines}
    for item in items:
        if item["kind"] == "set_field" and item["basis"] == INSTRUCTION and item["field"] == "unit":
            ln = res_lines.get(item["line"])
            if ln is not None and ln.sku and pack_unit(ref.product(ln.sku), item["value"]) is None:
                raise RevisionRefused(422, "UNIT_NOT_DEFINED", f"{ln.sku} has no packaging unit with that name")


@dataclass(frozen=True)
class Corrected:
    """A checked batch applied to the head's choices: the payload to write and what it was built with."""
    choices: Choices
    built: Built
    ref: ReferenceSet
    rule_versions: dict


def corrected(conn: psycopg.Connection, head: dict, items: list[dict], *, actor: str, sources: dict) -> Corrected:
    """Check every item's evidence against `sources` (what the case may cite: harbor.corrections.Source by SHA-256),
    any price acceptance against the head's latest report, and apply the batch onto the head. Raises
    RevisionRefused; writes nothing. Shared by `revise` and an applied amendment (RC1-761)."""
    number = head["number"] + 1
    try:
        if any("quote" in ev for item in items for ev in item["evidence"]):
            for item in items:
                verify_evidence(sources, item)
        items = [{**item, "evidence": with_sources(sources, item["evidence"])} for item in items]
        prices = {}
        if any(item["kind"] == "accept_authoritative_price" for item in items):
            report = _latest_report(conn, head["id"])
            for item in items:
                if item["kind"] == "accept_authoritative_price":
                    prices[item["line"]] = check_acceptance(report, item)
        choices = apply_batch(head["payload"], items, revision=number, actor=actor, accepted_prices=prices,
                              sources=sources)
    except CorrectionRefused as err:
        raise _refused(err) from err
    ref = reference(head["rule_versions"]["reference"])
    try:
        built = build(ref, head["payload"]["draft"], head["payload"]["sender_addresses"],
                      choices.selections, choices.corrections, choices.acceptances, choices.line_edits,
                      date_cues=head["payload"].get("date_cues"), ship_cues=head["payload"].get("ship_cues"))
    except SelectionRefused as err:
        raise RevisionRefused(422, err.code, str(err)) from err
    _check_units(ref, built, items)
    versions = {k: v for k, v in head["rule_versions"].items() if not k.startswith(("resolver", "reference"))}
    return Corrected(choices, built, ref, _rule_versions(ref, versions))


Hook = Callable[[str], None]


def revise(database_url: str, case_id: str, *, expected_revision: int, actor: str, corrections: object,
           hook: Hook | None = None, line_edits: bool = False) -> dict:
    """Append one revision recording a batch of evidenced corrections (RC1-746, ADR 0018). The batch succeeds or
    fails as a whole. The caller names the revision it looked at; if it is no longer current the write is refused
    with 409 and a diff. Actor and revision number are set here, never by the client. Quotes may cite the case's own
    originals and, for anything but a transcription, the originals an applied amendment granted it (RC1-761).
    `hook` names points for race tests. `line_edits` enables add_line and remove_line (ADR 0027); the API passes
    the deployment's setting, and it is off unless set."""
    hook = hook or (lambda point: None)
    try:
        items = order_batch(parse_batch(corrections, line_edits=line_edits))
    except CorrectionRefused as err:
        raise _refused(err) from err
    try:
        with connect(database_url) as conn, conn.transaction():
            assert_revisable(conn, case_id)
            hook("revise_case_locked")
            head = current(conn, case_id)
            if head is None:
                raise RevisionRefused(409, "NO_DRAFT", "This case has no draft to revise.")
            if head["number"] != expected_revision:
                raise stale(conn, case_id, expected_revision, head)
            _refuse_before_carry_forward(conn, case_id)
            number = head["number"] + 1
            out = corrected(conn, head, items, actor=actor, sources=citable_sources(conn, case_id))
            built = out.built
            kind = "selection" if all(i["kind"].startswith("select_") for i in items) else "correction"
            try:
                row = _insert(conn, case_id=case_id, number=number, parent_id=head["id"],
                              extraction_result_id=head["extraction_result_id"], kind=kind, built=built,
                              source_set=head["source_set"], rule_versions=out.rule_versions,
                              actor=actor, reason="; ".join(i["reason"] for i in items))
            except psycopg.errors.UniqueViolation as err:
                raise _LostRace from err
            _after_revision(conn, case_id, row["id"], built.payload, actor)
            hook("revise_before_commit")
            job = conn.execute("SELECT id FROM jobs WHERE revision_id = %s AND kind = 'validate' "
                               "AND state IN ('queued', 'running')", (row["id"],)).fetchone()
    except _LostRace:
        # Another writer committed this number first; this transaction is gone, so read the conflict afresh.
        with connect(database_url) as conn:
            raise stale(conn, case_id, expected_revision) from None
    return {"number": row["number"], "kind": kind, "payload_sha256": row["payload_sha256"].strip(),
            "resolution": built.resolution.to_json(), "validation_job": job["id"] if job else None,
            "added_lines": out.choices.added}


def _refused(err: CorrectionRefused) -> RevisionRefused:
    detail = {k: v for k, v in (("item", err.item), ("detail", err.detail or None)) if v is not None}
    return RevisionRefused(err.status, err.code, err.message, detail=detail or None)


def select(database_url: str, case_id: str, *, expected_revision: int, actor: str, selection: dict) -> dict:
    """One customer or product choice (RC1-743's interface), written through `revise`."""
    return revise(database_url, case_id, expected_revision=expected_revision, actor=actor,
                  corrections=[_choice(selection)])


# --- carry-forward after a verified no-create rejection (RC1-767, ADR 0022) ------------------------------------------

def pending_reopening(conn: psycopg.Connection, case_id: str) -> dict | None:
    """The case's latest reopening if its carry-forward revision does not exist yet, else None."""
    return conn.execute(
        "SELECT r.* FROM case_reopenings r WHERE r.case_id = %s "
        "AND NOT EXISTS (SELECT 1 FROM revisions v WHERE v.reopening_id = r.id) "
        "AND r.id = (SELECT max(id) FROM case_reopenings WHERE case_id = %s)", (case_id, case_id)).fetchone()


def _refuse_before_carry_forward(conn: psycopg.Connection, case_id: str) -> None:
    r = pending_reopening(conn, case_id)
    if r is not None:
        raise RevisionRefused(409, "CARRY_FORWARD_REQUIRED", "The ERP rejected the approved order. Carry the approved "
                                                             "revision forward, citing the rejection, before anything "
                                                             "else.", detail={"reopening_id": r["id"]})


def carry_forward(database_url: str, case_id: str, *, expected_revision: int, actor: str, reason: object) -> dict:
    """Start the replacement decision (SU-07, AT-25): a reviewer carries the approved revision forward as a new
    revision citing the rejection. Its business content is the parent's; it is validated afresh, and only it (or a
    later revision) can be approved. 409 when nothing awaits a carry-forward, when the revision is stale, or when the
    case stays submission_rejected because a submission conflict blocks reopening."""
    text = reason.strip() if isinstance(reason, str) else ""
    if not 3 <= len(text) <= 500:
        raise RevisionRefused(422, "REASON_REQUIRED", "A carry-forward needs a reason (3-500 characters).")
    with connect(database_url) as conn, conn.transaction():
        case = conn.execute("SELECT status FROM cases WHERE id = %s FOR NO KEY UPDATE", (case_id,)).fetchone()
        if case is None:
            raise RevisionRefused(404, "NOT_FOUND", "No such case.")
        if case["status"] == "submission_rejected":
            blocked = conn.execute(
                "SELECT v.blocking_conflicts FROM approval_invalidations v JOIN submission_intents i "
                "ON i.id = v.intent_id WHERE i.case_id = %s ORDER BY i.created_at DESC LIMIT 1", (case_id,)).fetchone()
            if blocked is not None and blocked["blocking_conflicts"]:
                raise RevisionRefused(409, "REOPEN_BLOCKED_BY_CONFLICT",
                                      "The ERP rejected this submission, but the destination's answers about this "
                                      "PO disagree. Reopening waits for that conflict to be resolved.",
                                      detail={"conflicts": blocked["blocking_conflicts"]})
        assert_revisable(conn, case_id)
        head = current(conn, case_id)
        if head is None:
            raise RevisionRefused(409, "NO_DRAFT", "This case has no draft to carry forward.")
        if head["number"] != expected_revision:
            raise stale(conn, case_id, expected_revision, head)
        r = pending_reopening(conn, case_id)
        if r is None:
            raise RevisionRefused(409, "NOTHING_TO_CARRY_FORWARD", "This case has no rejected approval awaiting a "
                                                                   "carry-forward.")
        inv = conn.execute("SELECT reasons FROM approval_invalidations WHERE intent_id = %s",
                           (r["intent_id"],)).fetchone()
        basis = {"reopening_id": r["id"], "intent_id": str(r["intent_id"]), "approval_id": str(r["approval_id"]),
                 "rejected_attempt_id": r["rejected_attempt_id"], "reasons": inv["reasons"]}
        same = Built(head["payload"], head["payload_sha256"].strip(), None)   # business content unchanged
        row = _insert(conn, case_id=case_id, number=head["number"] + 1, parent_id=head["id"],
                      extraction_result_id=head["extraction_result_id"], kind="carry_forward", built=same,
                      source_set=head["source_set"], rule_versions=head["rule_versions"], actor=actor, reason=text,
                      reopening_id=r["id"], basis=basis)
        _after_revision(conn, case_id, row["id"], head["payload"], actor)
        job = conn.execute("SELECT id FROM jobs WHERE revision_id = %s AND kind = 'validate' "
                           "AND state IN ('queued', 'running')", (row["id"],)).fetchone()
    return {"number": row["number"], "kind": "carry_forward", "payload_sha256": row["payload_sha256"].strip(),
            "parent": head["number"], "basis": basis, "reason": text,
            "validation_job": job["id"] if job else None}
