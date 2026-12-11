"""Exception history across revisions and revalidations (RC1-746, ADR 0018; PRD section 9).

Written in the transaction that stores a report, under the case row lock, and only for a report on the current
revision. A blocking exception's history is a sequence of events on its stable `exception_key`:

- `opened`: the first time a key blocks; `reopened`: a key that was resolved or superseded blocks again. A key that is
  still open writes nothing: "still open since" is read from its last opening.
- `resolved`: the same check, on the same scope, ran and passed.
- `superseded`: the key no longer blocks for another reason. The check now gives another key (its SKU changed), cannot
  run because an earlier check failed, its line was removed (`line_removed`, naming the removal's basis, revision,
  actor and finding: RC1-763), or it was addressed and is kept as a warning.

A line edit in a revision that changed a rule's inputs is named in the event's `why.line_edits` with its basis, so a
transcription that repaired the document's lines reads differently from an instruction that changed the order.

Each event says what triggered the comparison (a new revision, or a revalidation of the same revision with new facts)
and its cause, judged from the rule's own inputs and the facts it reads, not from "something on this line changed":

- `correction`: a revision in between changed this rule's inputs, and the facts it reads did not change. The
  revision's actor and reason are recorded.
- `facts`: only the facts it reads changed (a price or stock move in the ERP, a new observation). No actor.
- `mixed`: both changed. The revision is recorded, and so are the facts before and after, so neither is blamed alone.
- `uncertain`: a fact-reading rule changed with neither visible; `dependency`: any other rule whose own inputs did not
  change (an upstream check changed).

History is a record. Approval reads the report, never this.
"""

import psycopg
from psycopg.types.json import Jsonb

from harbor.corrections import diff

BLOCKING = "blocking"
OPEN = ("opened", "reopened")
FACT_RULES = frozenset({"line.price", "stock.available", "facts.freshness", "facts.versions", "line.confirmed_amount",
                        "order.confirmed_subtotal"})
_LINE_DOC = ("quantity", "unit", "unit_price", "amount", "product", "price_acceptance", "line", "status")


def _lines(e: dict) -> list[int]:
    return list(e.get("lines") or ([e["line"]] if e.get("line") is not None else []))


def _inputs(scope: dict):
    """The review-view paths a rule reads from the revision (ADR 0018). A change elsewhere, even on the same line,
    did not change this rule's inputs: a quantity change does not reprice a line."""
    rule, field, lines = scope["rule"], scope.get("field"), set(scope["lines"])

    def line_part(path: str) -> tuple[int | None, str]:
        parts = path.split(".")
        if parts[0] != "lines":
            return None, path
        return int(parts[1]), parts[2] if len(parts) > 2 else "line"

    def reads(path: str) -> bool:
        line, part = line_part(path)
        if part in ("line", "status") and line in lines:
            return True                 # the whole line was added or removed: every rule on it read it
        if rule in ("line.price", "line.price_accepted"):
            return path == "customer" or (line in lines and part in ("product", "unit_price", "unit",
                                                                     "price_acceptance"))
        if rule == "line.product":
            return path == "customer" or (line in lines and part == "product")
        if rule == "line.quantity":
            return path == "customer" or (line in lines and part in ("product", "quantity", "unit", "normalized"))
        if rule in ("line.arithmetic", "line.confirmed_amount"):
            return line in lines and part in _LINE_DOC
        if rule == "stock.available":
            return path == "customer" or (line in lines and part in ("product", "normalized"))
        if rule.startswith("order."):
            return path in ("customer", "header.stated_subtotal") or (line is not None and part in _LINE_DOC)
        if rule == "charges.amount":
            return path.startswith("charges.")
        if rule.startswith("facts."):
            return False
        if rule == "header.customer":
            return path == "customer"
        if rule == "header.ship_to":
            return path in ("customer", "ship_to_address_id", "header.ship_to")
        return path == "customer" or path == f"header.{field}" or (line is not None and line in lines)
    return reads


def _facts_seen(report: dict, scope: dict, sku: str | None) -> object:
    """The facts a fact-reading rule saw in one report, comparable across reports; None for other rules."""
    rule, lines = scope["rule"], set(scope["lines"])
    order = {ol["line"]: ol for ol in report["order"]["lines"]}
    if rule in ("line.price", "line.price_accepted", "line.confirmed_amount"):
        return [(order[n]["sku"], order[n]["unit_price"], order[n]["price_unit"]) for n in sorted(lines) if n in order]
    if rule == "order.confirmed_subtotal":
        return [(ol["sku"], ol["unit_price"], ol["price_unit"]) for ol in report["order"]["lines"]]
    if rule == "stock.available":
        return [c["observed"] for c in report["checks"] if c["rule"] == rule and c["sku"] == sku]
    if rule.startswith("facts."):
        return [report["facts"].get("observed_at"), report["facts"].get("versions")]
    return None


def _line_edit(change: dict) -> dict:
    """A whole-line diff entry as history names it: which line, added or removed, on what basis, in which revision."""
    side = change["after"] if change["after"] and "status" in change["after"] else change["before"] or {}
    status = side.get("status") or {}
    state = "added" if change["before"] is None or not any(k != "status" for k in change["before"]) else "removed"
    return {"line": change["line"], "change": state, "basis": status.get("basis"), "revision": status.get("revision")}


def _same_skus(a: list, b: list) -> bool:
    """Price facts are comparable only for the same products: a product change is an input change, not a fact."""
    return [x[0] for x in a if isinstance(x, tuple | list)] == [x[0] for x in b if isinstance(x, tuple | list)]


def _state(conn: psycopg.Connection, case_id: str) -> dict[str, dict]:
    return {r["exception_key"]: r for r in conn.execute(
        "SELECT DISTINCT ON (exception_key) exception_key, event, code, rule, line, field, sku, detail "
        "FROM exception_events WHERE case_id = %s ORDER BY exception_key, id DESC", (case_id,)).fetchall()}


def _closing(prev: dict, report: dict, removed: dict[int, dict] | None = None) -> tuple[str, dict]:
    """Why an open key no longer blocks: resolved (its check passed) or superseded (and how). `removed` holds the
    current revision's removal records by line."""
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
        edit = (removed or {}).get(prev["line"])
        if edit is not None:
            out = {"how": "line_removed", "basis": edit["basis"], "revision": edit["revision"], "actor": edit["actor"],
                   "reason": edit["reason"]}
            if edit.get("finding"):
                out["finding"] = edit["finding"]
            return "superseded", out
        return "superseded", {"how": "line_gone"}
    return "superseded", {"how": "not_checked"}


def record(conn: psycopg.Connection, case_id: str, revision_id: int, report_id: int, report: dict) -> list[dict] | None:
    """Compare a newly stored report with the case's history and append the changes. Returns the events written, or
    None when the report's revision is no longer current (the report is kept; it is not history), or when the case
    was closed while the validation ran: rejected (RC1-764), or closed by a decision on its link, as linked_closed or
    linked_repeat (RC1-761). That report is inert, kept as evidence and never history."""
    case = conn.execute("SELECT status FROM cases WHERE id = %s FOR NO KEY UPDATE", (case_id,)).fetchone()
    if case is None or case["status"] in ("rejected", "linked_closed", "linked_repeat"):
        return None
    head = conn.execute("SELECT id, number, payload FROM revisions WHERE case_id = %s ORDER BY number DESC LIMIT 1",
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
    before = None if prev is None else conn.execute(
        "SELECT report FROM validation_reports WHERE id = %s", (prev["report_id"],)).fetchone()["report"]

    def cause(scope: dict, sku: str | None) -> dict:
        """correction: only a reviewer changed this rule's inputs. facts: only the facts it reads changed. mixed: both,
        so neither is blamed alone. uncertain: a fact-reading rule changed with neither visible. dependency: an
        upstream check changed (a non-fact rule whose own inputs did not)."""
        if trigger == "first":
            return {"cause": "first_validation"}
        reads = _inputs(scope)
        touching = [(rev, [c for c in changes if reads(c["path"])]) for rev, changes in steps]
        touching = [(rev, [c["path"] for c in hit], hit) for rev, hit in touching if hit]
        edits = [_line_edit(c) for _, _, hit in touching for c in hit if c["field"] == "line"]
        seen_before, seen_now = _facts_seen(before, scope, sku), _facts_seen(report, scope, sku)
        facts_moved = seen_before is not None and seen_before != seen_now and (
            not touching or scope["rule"].startswith("facts.") or _same_skus(seen_before, seen_now))
        detail = {"inputs_changed": sorted({p for _, paths, _ in touching for p in paths})}
        if edits:
            detail["line_edits"] = edits
        if facts_moved:
            detail["facts"] = {"before": seen_before, "after": seen_now}
        if touching:
            rev = touching[-1][0]
            return {"cause": "mixed" if facts_moved else "correction", "caused_by_revision_id": rev["id"],
                    "actor": rev["created_by"], "reason": rev["reason"], "why": detail}
        if facts_moved:
            return {"cause": "facts", "why": detail}
        return {"cause": "uncertain" if scope["rule"] in FACT_RULES else "dependency", "why": detail}

    removed = {e["line"]: e for e in head["payload"].get("line_edits", []) if e["op"] == "remove"}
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
        event, detail = _closing(last, report, removed)
        events.append({"key": key, "event": event, "code": last["code"], "rule": last["rule"], "line": last["line"],
                       "field": last["field"], "sku": last["sku"],
                       "scope": {"rule": last["rule"], "field": last["field"], "lines": last["detail"]["lines"]},
                       "detail": {**detail, "lines": last["detail"]["lines"], "index": last["detail"].get("index")}})
    for ev in events:
        why = cause(ev["scope"], ev["sku"])
        ev.update(why)
        conn.execute(
            "INSERT INTO exception_events (case_id, report_id, exception_key, event, code, rule, line, field, sku, "
            "cause, caused_by_revision_id, actor, reason, detail) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (case_id, report_id, ev["key"], ev["event"], ev["code"], ev["rule"], ev["line"], ev["field"], ev["sku"],
             why["cause"], why.get("caused_by_revision_id"), why.get("actor"), why.get("reason"),
             Jsonb({**ev["detail"], "trigger": trigger, "why": why.get("why", {})})))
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
                                                                  if k not in ("trigger", "lines", "index", "why")},
                                "why": r["detail"].get("why", {}),
                                "at": r["created_at"].isoformat()})
    return list(out.values())
