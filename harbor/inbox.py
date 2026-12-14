"""The review inbox (RC1-818, ADR 0047; PRD 6.1): the cases a reviewer can open, one page at a time.

Read-only and scoped like every other read: a case outside the caller's scope is not listed. Each row carries what a
reviewer triages by: case ID, customer or Unresolved, PO or Missing, received time, state, blocker count and last
activity. The blocker count is the case screen's own: the blocking exceptions of the current revision's latest
validation report plus the identity blockers (harbor.identity.blockers), so the list and the screen never disagree.

Paging is keyset on (received_at, id), oldest first by default: business age is time since receipt, and the case
that has waited longest is the first one a reviewer should see. Cases from a retired dataset epoch stay readable but
can never be approved (ADR 0031), so they are listed only on request.
"""

import base64
import binascii
import json
import re
from datetime import datetime

from harbor.datasets import current_epoch, epoch_status
from harbor.db import connect
from harbor.identity import blockers as identity_blockers
from harbor.revisions import reference

STATES = frozenset({
    "received", "extracting", "draft_ready", "technical_hold", "needs_manual", "approved", "submitting",
    "outcome_unknown", "submitted", "rejected", "submission_rejected", "linked_repeat", "submission_hold",
    "linked_closed"})
SORTS = ("oldest", "newest")
DEFAULT_LIMIT, MAX_LIMIT = 50, 100
MAX_QUERY = 100
_ID_PREFIX = re.compile(r"^[0-9a-f-]{4,36}$")


class InboxRefused(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message = status, code, message


def _encode(received_at: datetime, case_id: str) -> str:
    raw = json.dumps({"v": 1, "r": received_at.isoformat(), "i": case_id}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode(cursor: str) -> tuple[datetime, str]:
    try:
        raw = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if raw.get("v") != 1:
            raise ValueError("version")
        return datetime.fromisoformat(raw["r"]), str(raw["i"])
    except (ValueError, KeyError, TypeError, binascii.Error) as exc:
        raise InboxRefused(400, "INVALID_CURSOR", "The cursor is not one this server issued.") from exc


def _like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _customer_name(version: str | None, customer_id: str | None) -> str | None:
    if not customer_id or not version:
        return None
    try:
        ref = reference(version)
    except (FileNotFoundError, ValueError):
        return None
    return next((c.name for c in ref.customers if c.id == customer_id), None)


def list_cases(database_url: str, scope: str, *, state: str | None = None, query: str | None = None,
               sort: str = "oldest", include_retired: bool = False, limit: int | None = None,
               cursor: str | None = None) -> dict:
    if state is not None and state not in STATES:
        raise InboxRefused(400, "INVALID_STATE", f"state is one of {', '.join(sorted(STATES))}.")
    if sort not in SORTS:
        raise InboxRefused(400, "INVALID_SORT", "sort is oldest or newest.")
    n = DEFAULT_LIMIT if limit is None else limit
    if not 1 <= n <= MAX_LIMIT:
        raise InboxRefused(400, "INVALID_LIMIT", f"limit is 1..{MAX_LIMIT}.")
    q = (query or "").strip()
    if len(q) > MAX_QUERY:
        raise InboxRefused(400, "INVALID_QUERY", f"Search text is at most {MAX_QUERY} characters.")

    where, args = ["c.scope = %s"], [scope]
    if state:
        where.append("c.status = %s")
        args.append(state)
    if q:
        # A case ID prefix, or part of the PO as written.
        terms = ["ci.po_original ILIKE %s"]
        args_q = [f"%{_like(q)}%"]
        if _ID_PREFIX.match(q.lower()):
            terms.append("c.id::text LIKE %s")
            args_q.append(f"{_like(q.lower())}%")
        where.append(f"({' OR '.join(terms)})")
        args += args_q
    after = None if cursor is None else _decode(cursor)
    if after is not None:
        where.append("(c.received_at, c.id) > (%s::timestamptz, %s::uuid)" if sort == "oldest"
                     else "(c.received_at, c.id) < (%s::timestamptz, %s::uuid)")
        args += [after[0], after[1]]
    order = "c.received_at, c.id" if sort == "oldest" else "c.received_at DESC, c.id DESC"

    with connect(database_url) as conn:
        epoch = current_epoch(conn)
        if not include_retired:
            where.append("c.dataset_epoch = %s")
            args.append(epoch)
        rows = conn.execute(
            "SELECT c.id, c.status, c.channel, c.received_at, c.dataset_epoch, "
            "ci.case_id IS NOT NULL AS has_identity, ci.customer_id, ci.po_original, "
            "rv.number AS revision, rv.rule_versions ->> 'reference' AS reference_version, "
            "rep.blocking, "
            "GREATEST(c.received_at, ev.at, rv.created_at, rep.validated_at) AS last_activity "
            "FROM cases c "
            "LEFT JOIN case_identities ci ON ci.case_id = c.id "
            "LEFT JOIN LATERAL (SELECT id, number, rule_versions, created_at FROM revisions "
            "  WHERE case_id = c.id ORDER BY number DESC LIMIT 1) rv ON true "
            "LEFT JOIN LATERAL (SELECT r.validated_at, (SELECT count(*) FROM jsonb_array_elements(r.report -> "
            "  'exceptions') e WHERE e ->> 'severity' = 'blocking') AS blocking FROM validation_reports r "
            "  WHERE r.revision_id = rv.id ORDER BY r.id DESC LIMIT 1) rep ON true "
            "LEFT JOIN LATERAL (SELECT max(created_at) AS at FROM case_events WHERE case_id = c.id) ev ON true "
            f"WHERE {' AND '.join(where)} ORDER BY {order} LIMIT %s",
            [*args, n + 1]).fetchall()
        more = len(rows) > n
        rows = rows[:n]
        statuses: dict[int, str] = {}
        out = []
        for r in rows:
            # The case screen shows identity blockers only once an identity row exists (harbor.identity.summary).
            ident = len(identity_blockers(conn, r["id"])) if r["has_identity"] else 0
            if r["dataset_epoch"] not in statuses:
                statuses[r["dataset_epoch"]] = epoch_status(conn, r["dataset_epoch"])
            out.append({
                "case_id": str(r["id"]), "status": r["status"], "channel": r["channel"],
                "received_at": r["received_at"].isoformat(), "last_activity_at": r["last_activity"].isoformat(),
                "revision": r["revision"],
                "customer": None if not r["customer_id"] else {
                    "id": r["customer_id"], "name": _customer_name(r["reference_version"], r["customer_id"])},
                "po": r["po_original"],
                "blockers": (r["blocking"] or 0) + ident,
                "dataset": {"epoch": r["dataset_epoch"], "status": statuses[r["dataset_epoch"]]},
            })
    return {"cases": out, "current_epoch": epoch,
            "next_cursor": _encode(rows[-1]["received_at"], str(rows[-1]["id"])) if more else None}
