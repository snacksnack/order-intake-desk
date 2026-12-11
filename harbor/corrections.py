"""Reviewer corrections (RC1-746, ADR 0018): typed, evidenced, applied as one atomic batch per revision.

A request is a list of corrections. This module checks their shape and evidence, refuses conflicting batches, applies
them in dependency order (customer, address, product, transcription, instruction, price acceptance) onto the current
revision's choices, and drops the choices a change invalidates. `harbor.revisions.revise` writes the result.

It also renders a revision as a flat review view, so a stale writer can be shown a field-level diff (AP-04).
"""

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import psycopg

from harbor.draft_views import (
    BASES,
    HEADER_FIELDS,
    INSTRUCTION,
    LINE_FIELDS,
    TRANSCRIPTION,
    effective_view,
    field_source,
    source_view,
)
from harbor.draft_views import lines as draft_lines
from harbor.extraction.evidence import check_value
from harbor.extraction.schema import Evidence
from harbor.money import MoneyError, format_price, parse_amount, parse_unit_price
from harbor.parsing import ParsedDocument, Segment
from harbor.resolution import parse_quantity
from harbor.validation import money_text

MAX_BATCH = 20
MAX_EVIDENCE = 10
MAX_TEXT = 2000
_SHA = re.compile(r"^[0-9a-f]{64}$")
_ORDER = {"select_customer": 0, "select_address": 1, "select_product": 2, TRANSCRIPTION: 3, INSTRUCTION: 4,
          "accept_authoritative_price": 5}
_KINDS = {"select_customer", "select_address", "select_product", "set_field", "accept_authoritative_price"}


class CorrectionRefused(Exception):
    def __init__(self, status: int, code: str, message: str, item: int | None = None, detail: dict | None = None):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message, self.item, self.detail = status, code, message, item, detail or {}


def _refuse(code: str, message: str, item: int | None = None, status: int = 422, **detail) -> CorrectionRefused:
    return CorrectionRefused(status, code, message, item, detail or None)


# --- shape -----------------------------------------------------------------------------------------------------------

def _text(raw: dict, key: str, i: int, limit: int = MAX_TEXT) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise _refuse("BAD_CORRECTION", f"{key} must be a non-empty string of at most {limit} characters", i)
    return value.strip()


def _line(raw: dict, i: int) -> int:
    value = raw.get("line")
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise _refuse("BAD_CORRECTION", "line must be a stable line ID (a positive integer)", i)
    return value


def _evidence(raw: dict, i: int) -> list[dict]:
    items = raw.get("evidence")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_EVIDENCE:
        raise _refuse("EVIDENCE_REQUIRED", f"give 1 to {MAX_EVIDENCE} evidence items: a source quote "
                                           "{artifact, segment, quote} or a reviewer note {note}", i)
    out = []
    for ev in items:
        if isinstance(ev, dict) and set(ev) == {"note"}:
            out.append({"note": _text(ev, "note", i)})
        elif isinstance(ev, dict) and set(ev) == {"artifact", "segment", "quote"}:
            if not isinstance(ev["artifact"], str) or not _SHA.match(ev["artifact"]):
                raise _refuse("BAD_EVIDENCE", "artifact must be the original's SHA-256", i)
            out.append({"artifact": ev["artifact"], "segment": _text(ev, "segment", i, 200),
                        "quote": _text(ev, "quote", i)})
        else:
            raise _refuse("BAD_EVIDENCE", "an evidence item is {artifact, segment, quote} or {note}", i)
    return out


def _check_value(field: str, value: str, i: int) -> None:
    if field == "quantity":
        qty = parse_quantity(value)
        if qty is None or qty <= 0:
            raise _refuse("BAD_VALUE", f"quantity {value!r} is not a positive number", i)
    elif field == "requested_date":
        try:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                raise ValueError
            date.fromisoformat(value)
        except ValueError:
            raise _refuse("BAD_VALUE", f"requested_date {value!r} is not an ISO date (YYYY-MM-DD)", i) from None
    elif field in ("amount", "stated_subtotal"):
        try:
            parse_amount(money_text(value))
        except MoneyError:
            raise _refuse("BAD_VALUE", f"{field} {value!r} is not an amount", i) from None
    elif field == "po_number" and len(value) > 64:
        raise _refuse("BAD_VALUE", "po_number is at most 64 characters", i)


def parse_batch(raw: object) -> list[dict]:
    """Check the shape of every correction. Returns normalized items with their position in the request."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_BATCH:
        raise _refuse("BAD_CORRECTION", f"send 1 to {MAX_BATCH} corrections")
    items = []
    for i, c in enumerate(raw):
        if not isinstance(c, dict) or c.get("kind") not in _KINDS:
            raise _refuse("BAD_CORRECTION", f"kind must be one of {sorted(_KINDS)}", i)
        item = {"kind": c["kind"], "position": i, "reason": _text(c, "reason", i), "evidence": _evidence(c, i)}
        if c["kind"] == "select_customer":
            item["customer_id"] = _text(c, "customer_id", i, 100)
        elif c["kind"] == "select_address":
            item["address_id"] = _text(c, "address_id", i, 100)
        elif c["kind"] == "select_product":
            override = c.get("override", False)
            if not isinstance(override, bool):
                raise _refuse("BAD_CORRECTION", "override must be true or false", i)
            item.update(line=_line(c, i), sku=_text(c, "sku", i, 100), override=override)
        elif c["kind"] == "set_field":
            basis = c.get("basis")
            if basis not in BASES:
                raise _refuse("BAD_CORRECTION", f"basis must be one of {list(BASES)}", i)
            field = c.get("field")
            line = _line(c, i) if c.get("line") is not None else None
            allowed = LINE_FIELDS if line is not None else HEADER_FIELDS
            if field not in allowed:
                raise _refuse("FIELD_NOT_CORRECTABLE", f"correctable {'line' if line else 'header'} fields are "
                                                       f"{sorted(allowed)}", i)
            value = _text(c, "value", i, 200)
            _check_value(field, value, i)
            if basis == TRANSCRIPTION and not any("quote" in ev for ev in item["evidence"]):
                raise _refuse("QUOTE_REQUIRED", "a transcription correction needs a quote from the source document",
                              i)
            item.update(basis=basis, field=field, line=line, value=value)
        else:
            try:
                price = parse_unit_price(money_text(_text(c, "price", i, 40)))
            except MoneyError:
                raise _refuse("BAD_VALUE", "price is not a unit price", i) from None
            item.update(line=_line(c, i), sku=_text(c, "sku", i, 100), price=price,
                        price_unit=_text(c, "price_unit", i, 40), currency=_text(c, "currency", i, 10).upper())
        items.append(item)
    return items


def _target(item: dict) -> tuple:
    kind = item["kind"]
    if kind == "set_field":
        return ("field", item["line"], item["field"])
    if kind in ("select_product", "accept_authoritative_price"):
        return (kind, item["line"])
    return (kind,)


def _rank(item: dict) -> int:
    return _ORDER[item["basis"] if item["kind"] == "set_field" else item["kind"]]


def order_batch(items: list[dict]) -> list[dict]:
    """Refuse a batch that corrects one target twice, or accepts a price next to the change that invalidates it.
    Return the items in dependency order."""
    seen: dict[tuple, int] = {}
    for item in items:
        t = _target(item)
        if t in seen:
            raise _refuse("CONFLICTING_CORRECTIONS", f"corrections {seen[t]} and {item['position']} both change "
                                                     f"{_describe(t)}", item["position"])
        seen[t] = item["position"]
    for item in items:
        if item["kind"] != "accept_authoritative_price":
            continue
        for t in (("select_customer",), ("select_product", item["line"])):
            if t in seen:
                raise _refuse("CONFLICTING_CORRECTIONS", f"a price acceptance cannot share a batch with a change of "
                                                         f"{_describe(t)}: accept the price once that revision is "
                                                         "validated", item["position"])
    return sorted(items, key=lambda it: (_rank(it), it["position"]))


def _describe(t: tuple) -> str:
    if t[0] == "field":
        return f"{t[2]} of line {t[1]}" if t[1] is not None else t[2]
    if len(t) == 2:
        return f"{'the product' if t[0] == 'select_product' else 'the price'} of line {t[1]}"
    return {"select_customer": "the customer", "select_address": "the ship-to address"}[t[0]]


# --- evidence --------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Source:
    """One original a quote may cite: its parse, and where it comes from. `case_id` is the case whose original it is;
    an inherited source (another case's original granted by an applied amendment, RC1-761) is never `own`."""
    document: ParsedDocument
    case_id: str
    position: int
    parser_version: str
    own: bool


def _parsed(doc: dict) -> ParsedDocument:
    return ParsedDocument(doc["artifact_id"], doc["kind"], doc["sha256"], [Segment(**seg) for seg in doc["segments"]],
                          doc["metadata"])


def case_sources(conn: psycopg.Connection, case_id: str, *, own: bool = True) -> dict[str, Source]:
    """A case's own originals, by artifact SHA-256 (the latest parser version of each artifact)."""
    rows = conn.execute(
        "SELECT DISTINCT ON (ca.position) ca.artifact_sha256, ca.position, pd.parser_version, pd.document "
        "FROM case_artifacts ca JOIN parsed_documents pd ON pd.case_id = ca.case_id AND pd.position = ca.position "
        "WHERE ca.case_id = %s ORDER BY ca.position, pd.created_at DESC", (case_id,)).fetchall()
    return {r["artifact_sha256"].strip(): Source(_parsed(r["document"]), str(case_id), r["position"],
                                                 r["parser_version"], own) for r in rows}


def inherited_sources(conn: psycopg.Connection, case_id: str) -> dict[str, Source]:
    """Other cases' originals this case may cite because an amendment citing them was applied to it (RC1-761): the
    exact parse the amendment was verified against, recorded in case_inherited_sources."""
    rows = conn.execute(
        "SELECT DISTINCT ON (s.artifact_sha256) s.artifact_sha256, s.source_case_id, s.position, s.parser_version, "
        "pd.document FROM case_inherited_sources s JOIN parsed_documents pd ON pd.case_id = s.source_case_id "
        "AND pd.position = s.position AND pd.parser_version = s.parser_version WHERE s.case_id = %s "
        "ORDER BY s.artifact_sha256, s.id", (case_id,)).fetchall()
    return {r["artifact_sha256"].strip(): Source(_parsed(r["document"]), str(r["source_case_id"]), r["position"],
                                                 r["parser_version"], False) for r in rows}


def citable_sources(conn: psycopg.Connection, case_id: str) -> dict[str, Source]:
    """What a correction on this case may quote: its own originals, then the ones applied amendments granted."""
    return {**inherited_sources(conn, case_id), **case_sources(conn, case_id)}


def case_documents(conn: psycopg.Connection, case_id: str) -> dict[str, ParsedDocument]:
    """The case's stored parses, by artifact SHA-256 (the latest parser version of each artifact)."""
    return {sha: src.document for sha, src in case_sources(conn, case_id).items()}


def verify_evidence(docs: dict[str, ParsedDocument | Source], item: dict) -> None:
    """Every quote must appear in the named segment of the named artifact, which must be one the case may cite. For
    a transcription, the corrected value must also appear in the quotes (the same rule extraction evidence passes),
    and every quote must be from the case's own original: a transcription says what *this* document says, so another
    case's original can support an instruction or a selection but never correct this case's source view (RC1-761)."""
    sources = {sha: d if isinstance(d, Source) else Source(d, "", 0, "", True) for sha, d in docs.items()}
    quotes = [ev for ev in item["evidence"] if "quote" in ev]
    for ev in quotes:
        if ev["artifact"] not in sources:
            raise _refuse("EVIDENCE_NOT_IN_CASE", "the quoted artifact is not an original of this case",
                          item["position"])
        if item.get("basis") == TRANSCRIPTION and not sources[ev["artifact"]].own:
            raise _refuse("TRANSCRIPTION_NEEDS_OWN_SOURCE", "a transcription corrects what this case's original "
                                                            "says: quote this case's original, not another case's",
                          item["position"], artifact=ev["artifact"])
    docs = {sha: src.document for sha, src in sources.items()}
    for ev in quotes:
        failures = check_value(docs[ev["artifact"]], "correction", ev["quote"],
                               [Evidence(segment=ev["segment"], quote=ev["quote"])])
        if failures:
            raise _refuse("EVIDENCE_NOT_VERIFIED", f"evidence check failed: {failures[0].reason}", item["position"],
                          artifact=ev["artifact"], segment=ev["segment"])
    if item.get("basis") == TRANSCRIPTION:
        joined = " ".join(" ".join(ev["quote"].split()) for ev in quotes).casefold()
        if " ".join(item["value"].split()).casefold() not in joined:
            raise _refuse("EVIDENCE_NOT_VERIFIED", f"the quotes do not contain the corrected value {item['value']!r}",
                          item["position"])


def with_sources(sources: dict, evidence: list[dict]) -> list[dict]:
    """Evidence as stored: each verified quote records the parse it was verified against (RC1-762, ADR 0025): the
    case whose original it is, the position and the parser version. Recorded at write time because nothing else can
    prove it later: a revision's timestamp is its transaction's start, and an inherited source may deliberately use
    an older parse. Copies of a choice into later revisions keep the record of the revision that made it. The client
    can never send `source` (parse_batch accepts exactly artifact, segment and quote)."""
    out = []
    for ev in evidence:
        src = sources.get(ev["artifact"]) if "quote" in ev else None
        if isinstance(src, Source):
            ev = {**ev, "source": {"case_id": str(src.case_id), "position": src.position,
                                   "parser_version": src.parser_version}}
        out.append(ev)
    return out


# --- applying a batch ------------------------------------------------------------------------------------------------

@dataclass
class Choices:
    selections: list[dict]
    corrections: list[dict]
    acceptances: list[dict]

    @classmethod
    def of(cls, payload: dict) -> "Choices":
        return cls(list(payload.get("selections", [])), list(payload.get("corrections", [])),
                   list(payload.get("acceptances", [])))


def _drop_unit_instructions(ch: Choices, line: int | None) -> None:
    ch.corrections = [c for c in ch.corrections if not (
        c["basis"] == INSTRUCTION and c["field"] == "unit" and (line is None or c.get("line") == line))]


def _prior(draft: dict, ch: Choices, item: dict) -> dict:
    interim = {"draft": draft, "corrections": ch.corrections}
    view = source_view(interim) if item["basis"] == TRANSCRIPTION else effective_view(interim)
    if item["line"] is None:
        f = view.get("header", {}).get(item["field"])
    else:
        line = next((ln for lid, ln in draft_lines(view) if lid == item["line"]), None)
        if line is None:
            raise _refuse("NO_SUCH_LINE", f"the draft has no line {item['line']}", item["position"])
        f = line.get(item["field"])
    return {"value": (f or {}).get("value"), "status": (f or {}).get("status", "missing"),
            "source": field_source(f)}


def apply_batch(payload: dict, items: list[dict], *, revision: int, actor: str,
                accepted_prices: dict[int, dict]) -> Choices:
    """Apply ordered items onto the current revision's choices. `accepted_prices` holds, per line, the server's
    authoritative figures each acceptance was checked against."""
    ch = Choices.of(payload)
    meta = {"revision": revision, "actor": actor}
    for item in items:
        common = {"reason": item["reason"], "evidence": item["evidence"], **meta}
        kind = item["kind"]
        if kind == "select_customer":
            # Every customer-dependent choice is made again: products, address, prices, unit interpretations.
            ch.selections = [s for s in ch.selections if s["kind"] not in ("customer", "product", "address")]
            ch.selections.append({"kind": "customer", "customer_id": item["customer_id"], **common})
            ch.acceptances = []
            _drop_unit_instructions(ch, None)
        elif kind == "select_address":
            ch.selections = [s for s in ch.selections if s["kind"] != "address"]
            ch.selections.append({"kind": "address", "address_id": item["address_id"], **common})
        elif kind == "select_product":
            line = item["line"]
            ch.selections = [s for s in ch.selections if not (s["kind"] == "product" and s["line"] == line)]
            choice = {"kind": "product", "line": line, "sku": item["sku"], **common}
            if item["override"]:
                choice["override"] = True
            ch.selections.append(choice)
            ch.acceptances = [a for a in ch.acceptances if a["line"] != line]
            _drop_unit_instructions(ch, line)
        elif kind == "set_field":
            prior = _prior(payload["draft"], ch, item)
            if prior["status"] == "present" and prior["value"] == item["value"]:
                raise _refuse("NO_CHANGE", f"{item['field']} is already {item['value']!r}", item["position"])
            ch.corrections = [c for c in ch.corrections if not (
                c["basis"] == item["basis"] and c.get("line") == item["line"] and c["field"] == item["field"])]
            ch.corrections.append({"basis": item["basis"], "field": item["field"], "line": item["line"],
                                   "value": item["value"], "prior": prior, **common})
        else:
            line = item["line"]
            ch.acceptances = [a for a in ch.acceptances if a["line"] != line]
            ch.acceptances.append({"line": line, **accepted_prices[line], **common})
    return ch


def check_acceptance(report: dict | None, item: dict) -> dict:
    """The server's authoritative figures for an acceptance, from the latest report on the current revision. The
    client's figures must equal them; they are never the authority."""
    line = item["line"]
    if report is None:
        raise _refuse("VALIDATION_PENDING", "the current revision has no report yet: accept the price once it is "
                                            "validated", item["position"], status=409)
    flagged = any(c["rule"] == "line.price" and c["line"] == line and c["outcome"] != "pass"
                  and c["code"] in ("PRICE_MISMATCH", "SOURCE_CONFLICT") and not c.get("blocked_by")
                  for c in report["checks"])
    order_line = next((ol for ol in report["order"]["lines"] if ol["line"] == line), None)
    if not flagged or order_line is None or order_line.get("unit_price") is None:
        raise _refuse("NOTHING_TO_ACCEPT", f"line {line} has no flagged quote with a known authoritative price",
                      item["position"])
    server = {"customer_id": report["order"]["customer_id"], "sku": order_line["sku"], "currency": "USD",
              "price_unit": order_line["price_unit"], "unit_price": order_line["unit_price"]}
    client = {"sku": item["sku"], "currency": item["currency"], "price_unit": item["price_unit"],
              "unit_price": format_price(item["price"])}
    if any(client[k] != server[k] for k in client) or Decimal(server["unit_price"]) != item["price"]:
        raise _refuse("ACCEPTANCE_MISMATCH", "the price you accepted is not the customer's current authoritative "
                                             "price", item["position"], server=server)
    return server


# --- review view and diff (AP-04) ------------------------------------------------------------------------------------

def _f(f: dict | None) -> dict:
    return {"value": (f or {}).get("value"), "status": (f or {}).get("status", "missing"), "source": field_source(f)}


def review_view(payload: dict) -> dict[str, object]:
    """Every approval-relevant value of a revision, flat, keyed by path."""
    view, res = effective_view(payload), payload["resolution"]
    out: dict[str, object] = {
        "customer": {"customer_id": res["customer"]["customer_id"], "status": res["customer"]["status"]},
        "ship_to_address_id": res["customer"].get("ship_to_address_id"),
    }
    header = view.get("header", {})
    for name in ("po_number", "requested_date", "ship_to", "stated_subtotal", "currency"):
        out[f"header.{name}"] = _f(header.get(name))
    for i, ch in enumerate(view.get("charges", []), start=1):
        out[f"charges.{i}"] = {"label": _f(ch.get("label")), "amount": _f(ch.get("amount"))}
    res_lines = {ln["line"]: ln for ln in res["lines"]}
    accepted = {a["line"]: a for a in payload.get("acceptances", [])}
    for lid, ln in draft_lines(view):
        r = res_lines.get(lid, {})
        out[f"lines.{lid}.product"] = {"sku": r.get("sku"), "status": r.get("status")}
        out[f"lines.{lid}.normalized"] = {k: r.get(k) for k in ("order_qty", "order_unit", "base_qty", "base_unit")}
        for name in ("quantity", "unit", "unit_price", "amount"):
            out[f"lines.{lid}.{name}"] = _f(ln.get(name))
        a = accepted.get(lid)
        out[f"lines.{lid}.price_acceptance"] = None if a is None else {
            k: a[k] for k in ("sku", "unit_price", "price_unit", "currency")}
    return out


def diff(before: dict, after: dict) -> list[dict]:
    """Field-level differences between two revision payloads."""
    a, b = review_view(before), review_view(after)
    out = []
    for path in sorted(set(a) | set(b)):
        if a.get(path) != b.get(path):
            parts = path.split(".")
            line = int(parts[1]) if parts[0] == "lines" else None
            out.append({"path": path, "line": line, "field": parts[-1], "before": a.get(path), "after": b.get(path)})
    return out
