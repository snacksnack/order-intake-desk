"""Exception history across revisions and revalidations (RC1-746, ADR 0018; PRD section 9).

Written in the transaction that stores a report, under the case row lock, and only for a report on the current
revision. A blocking exception's history is a sequence of events on its stable `exception_key`:

- `opened`: the first time a key blocks; `reopened`: a key that was resolved or superseded blocks again. A key that is
  still open writes nothing: "still open since" is read from its last opening.
- `resolved`: the same check, on the same scope, ran and passed.
- `superseded`: the key no longer blocks for another reason. The check now gives another key (its SKU changed), cannot
  run because an earlier check failed, its line is gone, or it was addressed and is kept as a warning.

Each event says what triggered the comparison (a new revision, or a revalidation of the same revision with new facts)
and its cause. The cause is `correction` only when the revisions in between changed this exception's own scope; then
the revision's actor and reason are recorded. A fact-reading check whose scope no reviewer touched is `facts`: a stock
or price change in the ERP is never attributed to the last reviewer. Anything else is `dependency`.

History is a record. Approval reads the report, never this.
"""

import psycopg
from psycopg.types.json import Jsonb

from harbor.corrections import diff

BLOCKING = "blocking"
OPEN = ("opened", "reopened")
FACT_RULES = frozenset({"line.price", "stock.available", "facts.freshness", "facts.versions"})
_HEADER_PATHS = {"po_number": {"header.po_number"}, "requested_date": {"header.requested_date"},
                 "ship_to": {"header.ship_to", "ship_to_address_id"}, "stated_subtotal": {"header.stated_subtotal"},
                 "currency": {"header.currency"}, "customer": {"customer"}}


def _lines(e: dict) -> list[int]:
    return list(e.get("lines") or ([e["line"]] if e.get("line") is not None else []))


def _touches(changes: list[dict], scope: dict) -> bool:
    """Did these field changes reach this exception's scope: its lines, its header field, or the customer?"""
    lines = set(scope["lines"])
    for c in changes:
        if c["path"] == "customer":
            return True
        if c["line"] is not None and (c["line"] in lines or scope["rule"].startswith("order.")):
            return True
        if c["path"] in _HEADER_PATHS.get(scope.get("field") or "", set()):
            return True
    return False


def _state(conn: psycopg.Connection, case_id: str) -> dict[str, dict]:
    return {r["exception_key"]: r for r in conn.execute(
        "SELECT DISTINCT ON (exception_key) exception_key, event, code, rule, line, field, sku, detail "
        "FROM exception_events WHERE case_id = %s ORDER BY exception_key, id DESC", (case_id,)).fetchall()}


def _closing(prev: dict, report: dict) -> tuple[str, dict]:
    """Why an open key no longer blocks: resolved (its check passed) or superseded (and how)."""
    scope = (prev["rule"], prev["line"], prev["field"], prev["sku"], prev["detail"].get("index"))
    for c in report["checks"]:
        if (c["rule"], c["line"], c["field"], c["sku"], c.get("index")) == scope and c["outcome"] == "pass":
            return "resolved", {"message": c["message"]}
    warning = next((e for e in report["exceptions"] if e["key"] == prev["exception_key"]), None)
    if warning is not None:
        return "superseded", {"how": "addressed", "message": warning["message"],
                              "superseded_by": warning["detail"].get("superseded_by")}
    same_place = [c for c in report["checks"] if (c["rule"], c["line"], c["field"]) == scope[:3]]
    if any(c.get("blocked_by") for c in same_place):
        return "superseded", {"how": "blocked", "blocked_by": next(c["blocked_by"] for c in same_place
                                                                    if c.get("blocked_by"))}
    if same_place:
        return "superseded", {"how": "scope_changed", "now": [c.get("sku") for c in same_place]}
    lines_now = {ln["line"] for ln in report["order"]["lines"]}
    if prev["line"] is not None and prev["line"] not in lines_now:
        return "superseded", {"how": "line_gone"}
    return "superseded", {"how": "not_checked"}


def record(conn: psycopg.Connection, case_id: str, revision_id: int, report_id: int, report: dict) -> list[dict] | None:
    """Compare a newly stored report with the case's history and append the changes. Returns the events written, or
    None when the report's revision is no longer current (the report is kept; it is not history)."""
    conn.execute("SELECT 1 FROM cases WHERE id = %s FOR NO KEY UPDATE", (case_id,))
    head = conn.execute("SELECT id, number FROM revisions WHERE case_id = %s ORDER BY number DESC LIMIT 1",
                        (case_id,)).fetchone()
    if head is None or head["id"] != revision_id:
        return None
    prev = conn.execute("SELECT report_id, revision_id FROM exception_history_runs WHERE case_id = %s "
                        "ORDER BY report_id DESC LIMIT 1", (case_id,)).fetchone()
    trigger = "first" if prev is None else ("revalidation" if prev["revision_id"] == revision_id else "revision")
    conn.execute("INSERT INTO exception_history_runs (report_id, revision_id, case_id, previous_report_id, trigger) "
                 "VALUES (%s, %s, %s, %s, %s)", (report_id, revision_id, case_id,
                                                 prev["report_id"] if prev else None, trigger))

    steps: list[tuple[dict, list[dict]]] = []   # (revision, its field changes), oldest first
    if trigger == "revision":
        revs = conn.execute(
            "SELECT id, number, created_by, reason, payload FROM revisions WHERE case_id = %s AND number BETWEEN "
            "(SELECT number FROM revisions WHERE id = %s) AND %s ORDER BY number",
            (case_id, prev["revision_id"], head["number"])).fetchall()
        steps = [(newer, diff(older["payload"], newer["payload"])) for older, newer in zip(revs, revs[1:],
                                                                                          strict=False)]

    def cause(scope: dict) -> dict:
        if trigger == "first":
            return {"cause": "first_validation"}
        if trigger == "revision":
            touching = [rev for rev, changes in steps if _touches(changes, scope)]
            if touching:
                rev = touching[-1]
                return {"cause": "correction", "caused_by_revision_id": rev["id"], "actor": rev["created_by"],
                        "reason": rev["reason"]}
        return {"cause": "facts" if scope["rule"] in FACT_RULES or trigger == "revalidation" else "dependency"}

    state = _state(conn, case_id)
    blocking = {e["key"]: e for e in report["exceptions"] if e["severity"] == BLOCKING}
    events = []
    for key, e in blocking.items():
        last = state.get(key)
        if last is not None and last["event"] in OPEN:
            continue
        events.append({"key": key, "event": "reopened" if last else "opened", "code": e["code"], "rule": e["rule"],
                       "line": e["line"], "field": e["field"], "sku": e["sku"],
                       "scope": {"rule": e["rule"], "field": e["field"], "lines": _lines(e)},
                       "detail": {"message": e["message"], "lines": _lines(e), "index": e.get("index")}})
    for key, last in state.items():
        if last["event"] not in OPEN or key in blocking:
            continue
        event, detail = _closing(last, report)
        events.append({"key": key, "event": event, "code": last["code"], "rule": last["rule"], "line": last["line"],
                       "field": last["field"], "sku": last["sku"],
                       "scope": {"rule": last["rule"], "field": last["field"], "lines": last["detail"]["lines"]},
                       "detail": {**detail, "lines": last["detail"]["lines"], "index": last["detail"].get("index")}})
    for ev in events:
        why = cause(ev["scope"])
        ev.update(why)
        conn.execute(
            "INSERT INTO exception_events (case_id, report_id, exception_key, event, code, rule, line, field, sku, "
            "cause, caused_by_revision_id, actor, reason, detail) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (case_id, report_id, ev["key"], ev["event"], ev["code"], ev["rule"], ev["line"], ev["field"], ev["sku"],
             why["cause"], why.get("caused_by_revision_id"), why.get("actor"), why.get("reason"),
             Jsonb({**ev["detail"], "trigger": trigger})))
    return events


def history(conn: psycopg.Connection, case_id: str) -> list[dict]:
    """Every exception key of the case with its current status and its events, oldest first."""
    rows = conn.execute(
        "SELECT e.exception_key, e.event, e.code, e.rule, e.line, e.field, e.sku, e.cause, e.actor, e.reason, "
        "e.detail, e.report_id, r.revision_id, rv.number AS revision, cr.number AS caused_by_revision, e.created_at "
        "FROM exception_events e JOIN exception_history_runs r ON r.report_id = e.report_id "
        "JOIN revisions rv ON rv.id = r.revision_id LEFT JOIN revisions cr ON cr.id = e.caused_by_revision_id "
        "WHERE e.case_id = %s ORDER BY e.id", (case_id,)).fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        entry = out.setdefault(r["exception_key"], {"key": r["exception_key"], "code": r["code"], "rule": r["rule"],
                                                    "line": r["line"], "field": r["field"], "events": []})
        entry["sku"] = r["sku"]
        entry["status"] = "open" if r["event"] in OPEN else r["event"]
        if r["event"] in OPEN:
            entry["open_since_revision"] = r["revision"]
        entry["events"].append({"event": r["event"], "revision": r["revision"], "report_id": r["report_id"],
                                "trigger": r["detail"].get("trigger"), "cause": r["cause"],
                                "caused_by_revision": r["caused_by_revision"], "actor": r["actor"],
                                "reason": r["reason"], "detail": {k: v for k, v in r["detail"].items()
                                                                  if k not in ("trigger", "lines", "index")},
                                "at": r["created_at"].isoformat()})
    return list(out.values())
