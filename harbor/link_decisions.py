"""Decide an amendment, a PO collision or a now-equal repeat (PRD IN-07, AP-05, section 5.4; RC1-761, ADR 0024).

`POST /api/cases/{secondary}/links/{link_id}/decision {decision, revisions: {this, logical}, reason, evidence,
corrections, client_request_id}`, capability `case.decide` (reviewers). A decision is made on the secondary case's
latest link and names the two revisions that link compared; anything else is 409 STALE_DECISION.

| link kind            | decisions                                                     |
|----------------------|---------------------------------------------------------------|
| `possible_amendment` | apply_amendment, dismiss_amendment, refer_external (submitted) |
| `external_amendment` | dismiss_amendment, refer_external                             |
| `po_collision`       | confirm_same_po, reject_same_po                               |
| `repeat_content`     | close_repeat                                                  |

- **apply_amendment** writes an `amendment` revision on the logical case from an RC1-746 correction batch. Each item
  is an instruction or a selection supported by a quote from the secondary's original: a quote from S proves what S
  says, so it never corrects the transcription of L's own document (transcriptions are refused here; they go through
  a correction on L citing L's original). The logical case must take a revision now (`revision_refusal` on its
  *current* status: frozen 409 CASE_FROZEN, submitted 422 EXTERNAL_AMENDMENT_REQUIRED). The S originals it cites are
  recorded in `case_inherited_sources` and the revision's `source_set`, and only then become citable by L's later
  corrections, again never for a transcription.
- **dismiss_amendment**, **refer_external** (only while the logical case is submitted) and **reject_same_po** close
  the secondary (`linked_closed`, identity role `closed`); the logical case is not touched. A rejected collision
  means "different POs": v1 cannot carry two orders whose POs normalize the same for one customer, so the customer is
  asked for a distinguishable PO.
- **confirm_same_po** binds a ruling to this pair and these two PO strings, and compares the pair again by content
  against the logical case's current revision and status: a proven repeat ends `linked_repeat`; changed content is a
  new open, blocking amendment link that needs its own decision.
- **close_repeat** closes a secondary left equal by a later revision of its logical case as `linked_repeat`.

One transaction, in the shared lock order (job, intent, case, identity). A decision takes no job or intent row. In
the case slot it takes both case rows FOR NO KEY UPDATE in ascending id order: only decisions hold two case rows, so
the order is global among them, and every other writer holds at most one case row and takes the identity key next,
which a decision has not taken yet. Never FOR UPDATE, so foreign-key KEY SHARE checks never wait on it (ADR 0017).
Then the identity key, then every check, then the writes: the decision row, the secondary's close (or the
replacement link), then the amendment revision and its inherited sources. The database checks each step
(migration 0014), and a deferred trigger checks at commit that the decision was carried out.

The secondary's queued validations are left to run: ERP reads only, and their reports are inert once it is closed.

Requests: an exact replay (same actor, request id and fingerprint) returns the original result with 200, including
a concurrent retry that waited for the first; the same id with another fingerprint is REQUEST_ID_REUSED.
"""

from collections.abc import Callable

import psycopg
from psycopg.types.json import Jsonb

from harbor.corrections import (
    TRANSCRIPTION,
    CorrectionRefused,
    _evidence,
    case_sources,
    citable_sources,
    order_batch,
    parse_batch,
    verify_evidence,
    with_sources,
)
from harbor.db import connect
from harbor.hashing import sha256_json
from harbor.identity import (
    _classify,
    _identity,
    _latest_link,
    _row_key,
    _set_role,
    decision_by_id,
    identity_of,
    lock_keys,
    revision_refusal,
)
from harbor.revisions import (
    RevisionRefused,
    _after_revision,
    _insert,
    corrected,
    current,
    pending_reopening,
)
from harbor.states import transition

FINGERPRINT_VERSION = "decide-1"
DECISIONS = ("apply_amendment", "dismiss_amendment", "refer_external", "confirm_same_po", "reject_same_po",
             "close_repeat")
ALLOWED = {"possible_amendment": ("apply_amendment", "dismiss_amendment", "refer_external"),
           "external_amendment": ("dismiss_amendment", "refer_external"),
           "po_collision": ("confirm_same_po", "reject_same_po"),
           "repeat_content": ("close_repeat",)}
CLOSING = ("apply_amendment", "dismiss_amendment", "refer_external", "reject_same_po")
EVIDENCE_REQUIRED = ("confirm_same_po", "reject_same_po")
NEXT_STEP = {"reject_same_po": "Different POs: v1 cannot carry two orders whose POs normalize the same for one "
                               "customer. Ask the customer for a PO that can be told apart and send it as a new "
                               "intake.",
             "refer_external": "The order was submitted: the change goes through the external amendment process.",
             "confirm_same_po": "The pair was compared again by content."}

Hook = Callable[[str], None]


class DecisionRefused(Exception):
    def __init__(self, status: int, code: str, message: str, detail: dict | None = None):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message, self.detail = status, code, message, detail


def fingerprint(scope: str, case_id: str, link_id: int, revisions: tuple[int, int], decision: str, reason: str,
                evidence: list[dict], items: list[dict] | None) -> str:
    return sha256_json([FINGERPRINT_VERSION, scope, str(case_id), link_id, list(revisions), decision, reason,
                        evidence, items])


def _check_shape(*, actor: str, decision: object, revisions: object, reason: object, evidence: object,
                 line_edits: bool = False,
                 corrections: object, client_request_id: object) -> tuple[str, tuple[int, int], list, list | None]:
    if not isinstance(client_request_id, str) or not 8 <= len(client_request_id) <= 200:
        raise DecisionRefused(400, "CLIENT_REQUEST_ID_REQUIRED", "client_request_id must be 8-200 characters.")
    if decision not in DECISIONS:
        raise DecisionRefused(422, "UNKNOWN_DECISION", f"decision is one of {list(DECISIONS)}.")
    revs = revisions if isinstance(revisions, dict) else {}
    pair = (revs.get("this"), revs.get("logical"))
    if set(revs) != {"this", "logical"} or any(isinstance(v, bool) or not isinstance(v, int) for v in pair):
        raise DecisionRefused(422, "INVALID_REQUEST", "revisions names the two revision numbers the link compared: "
                                                      "{this, logical}.")
    text = reason.strip() if isinstance(reason, str) else ""
    if not 3 <= len(text) <= 500:
        raise DecisionRefused(422, "REASON_REQUIRED", "A decision needs a reason (3-500 characters).")
    raw = [] if evidence is None else evidence
    if not isinstance(raw, list):
        raise DecisionRefused(422, "BAD_EVIDENCE", "evidence is a list of {artifact, segment, quote} or {note}.")
    if decision in EVIDENCE_REQUIRED and not raw:
        raise DecisionRefused(422, "EVIDENCE_REQUIRED", "Ruling on a PO collision needs evidence: a quote or a "
                                                        "reviewer note.")
    try:
        ev = _evidence({"evidence": raw}, None) if raw else []
    except CorrectionRefused as err:
        raise DecisionRefused(err.status, err.code, err.message) from None
    items = None
    if decision == "apply_amendment":
        try:
            items = order_batch(parse_batch(corrections, line_edits=line_edits))
        except CorrectionRefused as err:
            detail = {k: v for k, v in (("item", err.item), ("detail", err.detail or None)) if v}
            raise DecisionRefused(err.status, err.code, err.message, detail) from None
        for item in items:
            if item.get("basis") == TRANSCRIPTION:
                raise DecisionRefused(422, "AMENDMENT_TRANSCRIPTION", "An amendment applies what the later delivery "
                                      "asks for, as an instruction. A transcription corrects what the logical case's "
                                      "own original says: send it as a correction on that case, quoting it.",
                                      {"item": item["position"]})
    elif corrections not in (None, []):
        raise DecisionRefused(422, "CORRECTIONS_NOT_EXPECTED", "Only apply_amendment carries corrections.")
    if not (actor.startswith("okta:") and len(actor) > 5) and actor != "dev:local":
        raise DecisionRefused(403, "PERSON_REQUIRED", "Only a signed-in person can decide.")
    return text, (pair[0], pair[1]), ev, items


# --- results ---------------------------------------------------------------------------------------------------------

def _result(conn: psycopg.Connection, decision_id: int, replayed: bool) -> dict:
    d = conn.execute("SELECT * FROM case_link_decisions WHERE id = %s", (decision_id,)).fetchone()
    s = conn.execute("SELECT status FROM cases WHERE id = %s", (d["case_id"],)).fetchone()
    lc = conn.execute("SELECT status FROM cases WHERE id = %s", (d["logical_case_id"],)).fetchone()
    head = current(conn, str(d["logical_case_id"]))
    amendment = conn.execute(
        "SELECT r.number, r.source_set, j.id AS job FROM revisions r LEFT JOIN jobs j ON j.revision_id = r.id "
        "AND j.kind = 'validate' WHERE r.link_decision_id = %s ORDER BY j.id LIMIT 1", (decision_id,)).fetchone()
    replacement = conn.execute(
        "SELECT l.id, l.kind, rs.number AS this, rl.number AS logical FROM case_links l "
        "JOIN revisions rs ON rs.id = l.case_revision_id JOIN revisions rl ON rl.id = l.logical_revision_id "
        "WHERE l.confirms_decision_id = %s", (decision_id,)).fetchone()
    inherited = conn.execute(
        "SELECT artifact_sha256, position, parser_version, segments FROM case_inherited_sources "
        "WHERE decision_id = %s ORDER BY id", (decision_id,)).fetchall()
    return {"outcome": d["decision"], "replayed": replayed, "decision": decision_by_id(conn, decision_id),
            "case_status": s["status"],
            "logical_case": {"id": str(d["logical_case_id"]), "status": lc["status"], "revision": head["number"]},
            "amendment": None if amendment is None else {"revision": amendment["number"],
                                                         "validation_job": amendment["job"]},
            "replacement_link": None if replacement is None else {
                "id": replacement["id"], "kind": replacement["kind"],
                "revisions": {"this": replacement["this"], "logical": replacement["logical"]}},
            "inherited_sources": [{"artifact_sha256": r["artifact_sha256"].strip(), "position": r["position"],
                                   "parser_version": r["parser_version"], "segments": r["segments"]}
                                  for r in inherited],
            "next": NEXT_STEP.get(d["decision"])}


def _replay(conn: psycopg.Connection, actor: str, client_request_id: str, fp: str) -> dict | None:
    row = conn.execute("SELECT id, fingerprint FROM case_link_decisions WHERE actor = %s AND client_request_id = %s",
                       (actor, client_request_id)).fetchone()
    if row is None:
        return None
    if row["fingerprint"].strip() != fp:
        raise DecisionRefused(409, "REQUEST_ID_REUSED", "This client request id was already used for a different "
                                                        "request. Send a new id for a new request.")
    return _result(conn, row["id"], replayed=True)


def _link_view(conn: psycopg.Connection, link: dict | None) -> dict | None:
    if link is None:
        return None
    numbers = {r["id"]: r["number"] for r in conn.execute(
        "SELECT id, number FROM revisions WHERE id = ANY(%s)",
        ([x for x in (link["case_revision_id"], link["logical_revision_id"]) if x is not None],)).fetchall()}
    return {"id": link["id"], "kind": link["kind"], "logical_case_id": str(link["logical_case_id"]),
            "revisions": {"this": numbers.get(link["case_revision_id"]),
                          "logical": numbers.get(link["logical_revision_id"])}}


# --- the decision transaction ----------------------------------------------------------------------------------------

def _stale(conn, case_id: str, status: str, why: str) -> DecisionRefused:
    return DecisionRefused(409, "STALE_DECISION", f"This comparison is no longer current: {why}. Reload the case and "
                                                  "decide its current link.",
                           {"case_status": status, "current_link": _link_view(conn, _latest_link(conn, case_id))})


def _quoted(items: list[dict], sources: dict) -> dict[str, set[str]]:
    """The segments each source artifact is quoted at, across the batch."""
    out: dict[str, set[str]] = {}
    for item in items:
        for ev in item["evidence"]:
            if "quote" in ev and ev["artifact"] in sources:
                out.setdefault(ev["artifact"], set()).add(ev["segment"])
    return out


def _decide_locked(conn: psycopg.Connection, case_id: str, link_id: int, *, scope: str, actor: str, decision: str,
                   revisions: tuple[int, int], reason: str, evidence: list[dict], items: list[dict] | None,
                   client_request_id: str, fp: str, request_id: str | None, hook: Hook) -> tuple[int, object]:
    link = conn.execute("SELECT * FROM case_links WHERE id = %s AND case_id = %s", (link_id, case_id)).fetchone()
    if link is None:
        raise DecisionRefused(404, "NOT_FOUND", "This case has no such link.")
    logical_id = str(link["logical_case_id"])
    cases = {}
    for cid in sorted({case_id, logical_id}):     # the second case row: ascending id, both FOR NO KEY UPDATE
        cases[cid] = conn.execute("SELECT status, scope FROM cases WHERE id = %s FOR NO KEY UPDATE",
                                  (cid,)).fetchone()
    hook("decide_cases_locked")
    if cases[case_id]["scope"] != scope:
        raise DecisionRefused(404, "NOT_FOUND", "No such case.")
    hit = _replay(conn, actor, client_request_id, fp)          # a concurrent retry that waited for the first
    if hit is not None:
        return 200, hit
    s_status, l_status = cases[case_id]["status"], cases[logical_id]["status"]

    s_ident = _identity(conn, case_id)
    key = _row_key(s_ident)
    lock_keys(conn, [key])
    hook("decide_key_locked")
    s_ident = _identity(conn, case_id, lock=True)

    decided = conn.execute("SELECT id FROM case_link_decisions WHERE link_id = %s", (link_id,)).fetchone()
    if decided is not None:
        raise DecisionRefused(409, "LINK_DECIDED", "This link was already decided.",
                              {"decision": decision_by_id(conn, decided["id"])})
    if link["kind"] not in ALLOWED:
        raise DecisionRefused(422, "DECISION_NOT_ALLOWED", f"A {link['kind']} link takes no decision.")
    latest = _latest_link(conn, case_id)
    s_head, l_head = current(conn, case_id), current(conn, logical_id)
    named = _link_view(conn, link)["revisions"]
    if latest["id"] != link_id:
        raise _stale(conn, case_id, s_status, "a newer comparison was recorded for this case")
    if s_head["id"] != link["case_revision_id"] or l_head["id"] != link["logical_revision_id"]:
        raise _stale(conn, case_id, s_status, "a case has a newer revision")
    if (named["this"], named["logical"]) != revisions:
        raise _stale(conn, case_id, s_status, f"the link compared revisions {named['this']} and {named['logical']}")
    if s_status != "draft_ready" or s_ident is None or s_ident["role"] != "linked" \
            or str(s_ident["logical_case_id"]) != logical_id:
        raise _stale(conn, case_id, s_status, f"this case is {s_status}")
    if decision == "apply_amendment" and link["kind"] == "external_amendment":
        refusal = revision_refusal("submitted")
        raise DecisionRefused(refusal.status, refusal.code, refusal.message, {"logical_status": l_status})
    if decision not in ALLOWED[link["kind"]]:
        raise DecisionRefused(422, "DECISION_NOT_ALLOWED", f"A {link['kind']} link takes "
                                                           f"{', '.join(ALLOWED[link['kind']])}.")
    if decision == "refer_external" and l_status != "submitted":
        raise DecisionRefused(422, "DECISION_NOT_ALLOWED", f"Only a change to a submitted order is referred to the "
                                                           f"external amendment process; the logical case is "
                                                           f"{l_status}.", {"logical_status": l_status})
    if decision == "apply_amendment":
        refusal = revision_refusal(l_status)               # the logical case's current status, not the link's
        if refusal is not None:
            raise DecisionRefused(refusal.status, refusal.code, refusal.message, {"logical_status": l_status})
        if pending_reopening(conn, logical_id) is not None:
            raise DecisionRefused(409, "CARRY_FORWARD_REQUIRED", "The logical case awaits its carry-forward revision.")

    pair_sources = {**case_sources(conn, logical_id), **case_sources(conn, case_id)}
    if any("quote" in ev for ev in evidence):
        try:
            verify_evidence(pair_sources, {"evidence": evidence, "position": None})
        except CorrectionRefused as err:
            raise DecisionRefused(err.status, err.code, err.message, err.detail or None) from None

    built = granted = None
    if decision == "apply_amendment":
        s_sources = case_sources(conn, case_id, own=False)    # S's originals: support for instructions, not transcripts
        sources = {**s_sources, **citable_sources(conn, logical_id)}
        for item in items:
            if not any("quote" in ev and ev["artifact"] in s_sources for ev in item["evidence"]):
                raise DecisionRefused(422, "AMENDMENT_EVIDENCE_REQUIRED", "Each amendment item needs a quote from the "
                                                                          "later delivery's original.",
                                      {"item": item["position"]})
        try:
            out = corrected(conn, l_head, items, actor=actor, sources=sources)
        except RevisionRefused as err:
            raise DecisionRefused(err.status, err.code, err.message, err.detail) from None
        new_key, _ = identity_of(scope, out.built.payload, s_ident["dataset_epoch"])
        if new_key != key:
            raise DecisionRefused(422, "AMENDMENT_CHANGES_IDENTITY", "An amendment keeps the customer and the PO. A "
                                                                     "different customer or PO is a different order.")
        built = out
        granted = {sha: (s_sources[sha], segs) for sha, segs in _quoted(items, s_sources).items()}

    # --- writes: the decision, then the secondary, then the logical case's revision -----------------------------------
    decision_id = conn.execute(
        "INSERT INTO case_link_decisions (link_id, case_revision_id, logical_revision_id, decision, actor, reason, "
        "evidence, case_id, logical_case_id, scope, client_request_id, fingerprint, request_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (link_id, link["case_revision_id"], link["logical_revision_id"], decision, actor, reason,
         Jsonb(with_sources(pair_sources, evidence)), case_id, logical_id, scope, client_request_id, fp,
         request_id)).fetchone()["id"]
    hook("decide_decision_written")
    ref = {"decision_id": decision_id, "decision": decision, "link_id": link_id, "logical_case_id": logical_id}
    if decision in CLOSING:
        _set_role(conn, case_id, "closed", logical_id)
        transition(conn, case_id, "linked_closed", actor=actor, reason=reason, ref=ref, expect_from=("draft_ready",))
    elif decision == "close_repeat":
        _set_role(conn, case_id, "repeat", logical_id)
        transition(conn, case_id, "linked_repeat", actor=actor, reason=reason, ref=ref, expect_from=("draft_ready",))
    elif decision == "confirm_same_po":
        owner = _identity(conn, logical_id)
        kind, _ = _classify(conn, case_id=case_id, revision={"id": s_head["id"], "payload": s_head["payload"]},
                            parts=s_ident, owner=owner, actor=actor, confirms=decision_id)
        if kind == "repeat_content":
            _set_role(conn, case_id, "repeat", logical_id)
            transition(conn, case_id, "linked_repeat", actor=actor, reason=reason, ref=ref,
                       expect_from=("draft_ready",))
    if decision == "apply_amendment":
        provenance = {"decision_id": decision_id, "link_id": link_id, "case_id": case_id,
                      "case_revision": named["this"],
                      "artifacts": [{"artifact_sha256": sha, "position": src.position,
                                     "parser_version": src.parser_version, "segments": sorted(segs)}
                                    for sha, (src, segs) in sorted(granted.items())]}
        source_set = {**l_head["source_set"],
                      "amendment_sources": [*l_head["source_set"].get("amendment_sources", []), provenance]}
        row = _insert(conn, case_id=logical_id, number=l_head["number"] + 1, parent_id=l_head["id"],
                      extraction_result_id=l_head["extraction_result_id"], kind="amendment", built=built.built,
                      source_set=source_set, rule_versions=built.rule_versions, actor=actor, reason=reason,
                      link_decision_id=decision_id)
        hook("decide_revision_written")
        _after_revision(conn, logical_id, row["id"], built.built.payload, actor)
        for sha, (src, segs) in sorted(granted.items()):
            conn.execute(
                "INSERT INTO case_inherited_sources (case_id, source_case_id, decision_id, revision_id, position, "
                "artifact_sha256, parser_version, segments) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (logical_id, case_id, decision_id, row["id"], src.position, sha, src.parser_version, sorted(segs)))
    return 201, decision_id


def decide(database_url: str, case_id: str, link_id: int, *, scope: str, actor: str, decision: object,
           revisions: object, reason: object, evidence: object = None, corrections: object = None,
           client_request_id: object, request_id: str | None = None, hook: Hook | None = None,
           line_edits: bool = False) -> tuple[int, dict]:
    """Returns (HTTP status, body): 201 for a new decision, 200 for an exact replay. Raises DecisionRefused and then
    writes nothing."""
    hook = hook or (lambda point: None)
    case_id = str(case_id)
    text, revs, ev, items = _check_shape(actor=actor, decision=decision, revisions=revisions, reason=reason,
                                         line_edits=line_edits,
                                         evidence=evidence, corrections=corrections,
                                         client_request_id=client_request_id)
    fp = fingerprint(scope, case_id, link_id, revs, decision, text, ev, items)
    with connect(database_url) as conn:
        if conn.execute("SELECT 1 FROM cases WHERE id = %s AND scope = %s", (case_id, scope)).fetchone() is None:
            raise DecisionRefused(404, "NOT_FOUND", "No such case.")
        hit = _replay(conn, actor, client_request_id, fp)
        if hit is not None:
            return 200, hit
    try:
        with connect(database_url) as conn:
            with conn.transaction():
                status, out = _decide_locked(conn, case_id, link_id, scope=scope, actor=actor, decision=decision,
                                             revisions=revs, reason=text, evidence=ev, items=items,
                                             client_request_id=client_request_id, fp=fp, request_id=request_id,
                                             hook=hook)
                if status != 201:
                    return status, out
                hook("decide_before_commit")
            return 201, _result(conn, out, replayed=False)
    except psycopg.errors.UniqueViolation as err:
        if err.diag.constraint_name != "case_link_decisions_request":
            raise
        # The same actor and request id committed on another link meanwhile (two links do not share a case lock).
        with connect(database_url) as conn:
            hit = _replay(conn, actor, client_request_id, fp)
        if hit is not None:
            return 200, hit
        raise DecisionRefused(409, "REQUEST_ID_REUSED", "This client request id is in use by another request.") \
            from None
