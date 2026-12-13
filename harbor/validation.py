"""Commercial and availability validation (RC1-744; PRD 3.1, 9, 13, SU-04; AT-10..13).

Deterministic and model-free. `validate` checks one immutable revision against two kinds of input:

- **Rules** come from the versioned reference set the revision was resolved with: catalog packaging, price units,
  the money and quantity profile, the freshness limit. They change only by a new reference version.
- **Facts** are the customer's current prices and available stock, read through a `FactsSource` and stamped with
  when they were observed. `SnapshotFacts` reads the static reference snapshot (offline measurement and tests);
  `harbor.erp_facts.ErpFacts` reads the live ERP (RC1-759). Facts older than the profile limit are stale, a fact
  that is missing is unknown, and a source that could not be read makes the report incomplete.

Every check has a rule ID, an outcome (pass, fail or unknown), a severity, what was observed, what was expected
and its evidence. Unknown is not pass: any blocking check that did not pass makes the report not approvable. A check
that cannot run because an earlier check failed (no price without a product) is unknown and names the check it is
blocked by; it raises no exception of its own, because the earlier one already did.

Money follows Gate 0 section 2. Document arithmetic (TOTAL_MISMATCH) uses only what the document states; a quote
that differs from the customer's price is PRICE_MISMATCH only. Expected orders always carry the authoritative price,
labeled quoted, derived (no quote) or authoritative (after a mismatch). Repeated lines for one SKU stay distinct and
their base quantities are summed for the stock check (AT-13).
"""

import math
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from dataclasses import field as dc_field
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction
from typing import Protocol

from harbor.dates import CUE_VERSION, note_timing, read_requested_date
from harbor.draft_views import BASES, acceptance, effective_view, instructions_on, removal, source_view
from harbor.draft_views import lines as draft_lines
from harbor.hashing import sha256_json
from harbor.money import (
    DocLine,
    MoneyError,
    check_document_arithmetic,
    document_line_amount,
    format_amount,
    format_price,
    line_amount,
    parse_amount,
    parse_unit_price,
    subtotal,
    within_tolerance,
)
from harbor.reference import Product, ReferenceSet
from harbor.resolution import parse_quantity, quote_unit, resolve_product, resolve_unit
from harbor.shipping import split_request

RULESET_VERSION = "validate-1.8"
BLOCKING, WARNING = "blocking", "warning"
PASS, FAIL, UNKNOWN = "pass", "fail", "unknown"
_CURRENCY_USD = {"USD", "$", "US$", "USD$", "US DOLLARS", "DOLLARS"}
_MONEY_TEXT = re.compile(r"^\(?-?\$?\s*-?[\d,]*\.?\d+\)?$")


# --- facts -----------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class PriceFact:
    price_unit: str
    unit_price: Decimal


@dataclass(frozen=True)
class Facts:
    """Prices and stock as observed at one moment. None means the source could not supply that kind of fact.

    `errors` names every read that failed; any error makes the report incomplete, and its fact checks unknown.
    `observed_at` is None when nothing could be observed at all."""

    source: str                              # snapshot | erp
    observed_at: datetime | None
    versions: dict[str, str]                 # keys shared with ReferenceSet.versions are compared
    prices: dict[str, PriceFact] | None      # sku -> this customer's price
    available: dict[str, int] | None         # sku -> base units available
    errors: tuple[str, ...] = ()
    detail: dict = dc_field(default_factory=dict)   # source-specific metadata (dataset, the source's own clock)

    def meta(self) -> dict:
        meta = {"source": self.source,
                "observed_at": None if self.observed_at is None else self.observed_at.isoformat(),
                "versions": dict(self.versions)}
        if self.errors:
            meta["errors"] = list(self.errors)
        if self.detail:
            meta["detail"] = dict(self.detail)
        return meta


class FactsSource(Protocol):
    def fetch(self, customer_id: str | None, skus: Iterable[str]) -> Facts: ...


class SnapshotFacts:
    """The static reference snapshot, stamped with its own as_of: never presented as fresh. With the real clock,
    a report built on it is VALIDATION_STALE; offline measurement pins the clock to the snapshot instead."""

    def __init__(self, ref: ReferenceSet):
        self.ref = ref

    def fetch(self, customer_id: str | None, skus: Iterable[str]) -> Facts:
        wanted = set(skus)
        prices = None if customer_id is None else {
            p.sku: PriceFact(p.price_unit, p.unit_price) for p in self.ref.prices
            if p.customer_id == customer_id and p.sku in wanted}
        available = {s.sku: s.on_hand for s in self.ref.inventory.levels if s.sku in wanted}
        return Facts("snapshot", self.ref.inventory.as_of,
                     {"price_list": self.ref.versions["price_list"], "inventory": self.ref.versions["inventory"]},
                     prices, available)


# --- report ----------------------------------------------------------------------------------------------------------

@dataclass
class Check:
    rule: str
    outcome: str                  # pass | fail | unknown
    severity: str                 # blocking | warning
    code: str | None              # PRD section 9 exception code raised when this does not pass
    message: str
    line: int | None = None
    field: str | None = None
    sku: str | None = None
    lines: list[int] = dc_field(default_factory=list)
    observed: object = None
    expected: object = None
    evidence: list = dc_field(default_factory=list)
    detail: dict = dc_field(default_factory=dict)
    blocked_by: str | None = None
    index: int | None = None      # which of several same-scope items (a charge), part of the exception key

    @property
    def blocks(self) -> bool:
        return self.severity == BLOCKING and self.outcome != PASS

    @property
    def check_id(self) -> str:
        return ":".join(str(x) for x in (self.rule, self.line, self.field, self.sku, self.index) if x is not None)


def exception_key(code: str, rule: str, line: int | None, fld: str | None, sku: str | None,
                  index: int | None = None) -> str:
    """Stable identity for one blocker: the same problem on the same scope keys the same across runs. `line` is the
    stable line ID. `index` tells apart several items of one scope (charges, validate-1.1); it is left out when
    absent, so every other key is unchanged from validate-1.0."""
    parts = {"code": code, "rule": rule, "line": line, "field": fld, "sku": sku}
    if index is not None:
        parts["index"] = index
    return sha256_json(parts)[:24]


@dataclass
class Report:
    ruleset_version: str
    reference_version: str
    reference_versions: dict
    facts: dict
    validated_at: str
    complete: bool
    approvable: bool
    checks: list[Check]
    exceptions: list[dict]
    warnings: list[dict]
    order: dict

    def to_json(self) -> dict:
        return asdict(self)


# --- helpers ---------------------------------------------------------------------------------------------------------

def _field(f: dict | None) -> tuple[str, str | None]:
    if not f:
        return "missing", None
    value = f.get("value")
    status = f.get("status", "missing")
    if status == "present" and (value is None or not str(value).strip()):
        return "missing", None
    return status, (str(value).strip() if value is not None else None)


def _evidence(f: dict | None) -> list:
    return list(f.get("evidence", [])) if f else []


def money_text(text: str) -> str:
    """'$1,234.50' -> '1234.50'; '(12.50)' -> '-12.50'. Anything else is returned unchanged for parse to refuse."""
    t = text.strip()
    if not _MONEY_TEXT.match(t.replace(" ", "")):
        return t
    negative = t.startswith("(") and t.endswith(")") or "-" in t
    digits = re.sub(r"[^\d.]", "", t)
    return f"-{digits}" if negative else digits


def _parse(text: str | None, parser) -> Decimal | None:
    if text is None:
        return None
    try:
        return parser(money_text(text))
    except MoneyError:
        return None


def _round_places(value: Fraction, places: int) -> Fraction:
    scale = 10 ** places
    scaled = abs(value) * scale
    whole = int(scaled) + (1 if scaled - int(scaled) >= Fraction(1, 2) else 0)
    return Fraction(whole if value >= 0 else -whole, scale)


def _price_matches(quote: Decimal, expected: Fraction) -> bool:
    """A quote matches an authoritative price exactly, or its half-up rounding to four places (a per-order-unit
    price can need more places than a quote can carry)."""
    return Fraction(quote) in (expected, _round_places(expected, 4))


def _price_text(value: Fraction) -> str:
    rounded = _round_places(value, 4)
    text = format_price(Decimal(rounded.numerator) / Decimal(rounded.denominator))
    return text if rounded == value else f"~{text}"


@dataclass(frozen=True)
class _Quote:
    """How a line's quoted price is read: per order unit (the default) or per the product's price unit."""

    basis: str          # order_unit | price_unit
    qty_unit_size: int
    price_unit_size: int


def _quote_basis(product: Product | None, order_unit: str | None, qty: Decimal | None, quote: Decimal | None,
                 stated: Decimal | None, authoritative: Decimal | None) -> _Quote:
    order = _Quote("order_unit", 1, 1)
    if product is None or order_unit is None:
        return order
    o = product.pack(order_unit).base_units
    p = product.price_unit_size
    if o == p:
        return order
    by_price = _Quote("price_unit", o, p)
    if quote is not None and stated is not None and qty is not None:
        fits = [b for b in (order, by_price)
                if within_tolerance(stated, document_line_amount(DocLine(0, qty, quote, stated, b.qty_unit_size,
                                                                          b.price_unit_size)))]
        if len(fits) == 1:
            return fits[0]
    if quote is not None and authoritative is not None:
        fits = [b for b in (order, by_price) if _price_matches(quote, _expected_quote(authoritative, b, o, p))]
        if len(fits) == 1:
            return fits[0]
    return order


def _expected_quote(authoritative: Decimal, basis: _Quote, order_pack: int, price_pack: int) -> Fraction:
    """The customer's price restated in the quote's unit."""
    if basis.basis == "price_unit":
        return Fraction(authoritative)
    return Fraction(authoritative) * order_pack / price_pack


# --- the validator ---------------------------------------------------------------------------------------------------

def validate(ref: ReferenceSet, payload: dict, facts: Facts, validated_at: datetime) -> Report:
    """Validate one revision payload (as stored by harbor.revisions). The order is the effective view; document
    arithmetic is checked on the source view (ADR 0018). Their lines can differ (validate-1.2, ADR 0027): a line the
    customer added by instruction is in the order with no document quote, so it takes the authoritative price; a line
    the customer cancelled by instruction is out of the order but still in the document's arithmetic."""
    draft, source, resolution = effective_view(payload), source_view(payload), payload["resolution"]
    source_lines = dict(draft_lines(source))
    header = draft.get("header", {})
    checks: list[Check] = []
    add = checks.append
    res_exc = resolution.get("exceptions", [])

    def res_exception(code: str, line: int | None) -> dict | None:
        return next((e for e in res_exc if e["code"] == code and e["line"] == line), None)

    # --- header ------------------------------------------------------------------------------------------------
    customer_id = resolution["customer"]["customer_id"]
    if customer_id:
        add(Check("header.customer", PASS, BLOCKING, "CUSTOMER_UNRESOLVED", f"Customer {customer_id}",
                  field="customer", observed=customer_id,
                  evidence=[r for r in resolution["customer"]["reasons"]]))
    else:
        e = res_exception("CUSTOMER_UNRESOLVED", None) or {"message": "Customer identity is not established",
                                                           "detail": {}}
        add(Check("header.customer", FAIL, BLOCKING, "CUSTOMER_UNRESOLVED", e["message"], field="customer",
                  detail=e.get("detail", {})))

    status, po = _field(header.get("po_number"))
    if status == "present":
        add(Check("header.po", PASS, BLOCKING, "PO_MISSING_OR_COLLISION", f"PO {po}", field="po_number",
                  observed=po, evidence=_evidence(header.get("po_number"))))
    elif status == "contradictory":
        add(Check("header.po", FAIL, BLOCKING, "SOURCE_CONFLICT", "The sources give different PO numbers",
                  field="po_number", detail={"values": _candidates(header.get("po_number"))}))
    else:
        add(Check("header.po", FAIL if status == "missing" else UNKNOWN, BLOCKING, "PO_MISSING_OR_COLLISION",
                  f"PO number is {status}; clarify the reference", field="po_number", observed=status))

    status, _ = _field(header.get("ship_to"))
    address = resolution["customer"].get("ship_to_address_id")
    # An evidenced address selection settles conflicting ship-to evidence (RC1-746); the conflict stays visible.
    chosen = next((s for s in reversed(payload.get("selections", [])) if s["kind"] == "address"), None)
    # A split-shipment request is unsupported (PRD section 3, ADR 0039): it holds the case in place of the address
    # rules, and only a confirmed single delivery clears it, never an ordinary address pick.
    split = split_request(header.get("ship_to"), payload.get("ship_cues"))
    single = bool(chosen and chosen.get("single_delivery") and customer_id and address == chosen["address_id"])
    if split and not single:
        across = ", ".join(map(str, split["sites"])) or "more than one site"
        add(Check("header.ship_to", FAIL, BLOCKING, "UNSUPPORTED_TERMS",
                  f"The customer asked to split delivery across {across}; split "
                  "shipments are not supported. Reject, or record the one delivery address the customer confirms",
                  field="ship_to", evidence=split["evidence"],
                  detail={"reason": "split_shipment", "cue_version": split["cue_version"], "sites": split["sites"]}))
    elif status == "contradictory" and not (chosen and customer_id and address == chosen["address_id"]):
        add(Check("header.ship_to", FAIL, BLOCKING, "SOURCE_CONFLICT", "The sources give different ship-to "
                  "addresses", field="ship_to", detail={"values": _candidates(header.get("ship_to"))}))
    elif not customer_id:
        add(Check("header.ship_to", UNKNOWN, BLOCKING, "ADDRESS_UNRESOLVED", "Ship-to needs the customer first",
                  field="ship_to", blocked_by="header.customer"))
    elif address:
        conflict = {"values": _candidates(header.get("ship_to")), "selected_by": _by(chosen)} \
            if status == "contradictory" else {}
        add(Check("header.ship_to", PASS, BLOCKING, "ADDRESS_UNRESOLVED", f"Ship-to {address}", field="ship_to",
                  observed=address, evidence=_evidence(header.get("ship_to")), detail=conflict))
        if split:
            add(Check("header.ship_to_split", FAIL, WARNING, None,
                      f"The customer first asked to split delivery; one delivery to {address} was confirmed in "
                      f"revision {chosen['revision']}", field="ship_to", evidence=split["evidence"],
                      detail={"reason": "split_shipment", "sites": split["sites"], "selected_by": _by(chosen)}))
        if conflict:
            add(Check("header.ship_to_selected", FAIL, WARNING, None,
                      f"The sources gave different ship-to addresses; {address} was selected in revision "
                      f"{chosen['revision']}", field="ship_to", detail=conflict))
    else:
        add(Check("header.ship_to", FAIL, BLOCKING, "ADDRESS_UNRESOLVED",
                  "Ship-to is missing or is not one of the customer's approved addresses", field="ship_to",
                  observed=status))

    date_check, requested = _requested_date(header.get("requested_date"), validated_at.date(), payload.get("date_cues"))
    checks.append(date_check)

    status, currency = _field(header.get("currency"))
    if status == "missing" or (status == "present" and currency.upper() in _CURRENCY_USD):
        add(Check("header.currency", PASS, BLOCKING, "UNSUPPORTED_TERMS", "USD", field="currency",
                  observed=currency, expected="USD"))
    else:
        add(Check("header.currency", FAIL if status == "present" else UNKNOWN, BLOCKING, "UNSUPPORTED_TERMS",
                  f"Currency {currency or status} is not supported; v1 is USD only", field="currency",
                  observed=currency, expected="USD"))

    for i, charge in enumerate(draft.get("charges", []), start=1):
        checks.append(_charge(i, charge))

    # --- lines ---------------------------------------------------------------------------------------------------
    res_lines = {ln["line"]: ln for ln in resolution["lines"]}
    skus = sorted({ln["sku"] for ln in resolution["lines"] if ln.get("sku")})
    order_lines: list[dict] = []
    doc_by_line: dict[int, DocLine] = {}
    for i, line in draft_lines(draft):
        rl = res_lines[i]
        sku, base_qty = rl.get("sku"), rl.get("base_qty")
        product = ref.product(sku) if sku else None

        if sku:
            add(Check("line.product", PASS, BLOCKING, "AMBIGUOUS_PRODUCT", f"{sku}", line=i, field="sku",
                      observed=sku, evidence=rl.get("reasons", [])))
        else:
            e = res_exception("AMBIGUOUS_PRODUCT", i) or {"message": "No product", "detail": {}}
            add(Check("line.product", FAIL, BLOCKING, "AMBIGUOUS_PRODUCT", e["message"], line=i, field="sku",
                      detail=e.get("detail", {})))

        qty_status, qty_text = _field(line.get("quantity"))
        unit_status, _ = _field(line.get("unit"))
        # Both are shown when both fail (ADR 0044 decision 5): the quantity first, then the unit.
        unit_excs = [e for e in (res_exception("INVALID_QUANTITY", i), res_exception("UNKNOWN_UNIT", i)) if e]
        if base_qty is not None:
            add(Check("line.quantity", PASS, BLOCKING, "INVALID_QUANTITY",
                      f"{rl['order_qty']} {rl['order_unit']} = {base_qty} {rl['base_unit']}", line=i,
                      field="quantity", observed={"order_qty": rl["order_qty"], "order_unit": rl["order_unit"]},
                      expected={"base_qty": base_qty, "base_unit": rl["base_unit"]}))
        elif "contradictory" in (qty_status, unit_status):
            add(Check("line.quantity", FAIL, BLOCKING, "SOURCE_CONFLICT", "The sources give different quantities "
                      "or units", line=i, field="quantity" if qty_status == "contradictory" else "unit"))
        elif unit_excs:
            for unit_exc in unit_excs:
                add(Check("line.quantity", FAIL, BLOCKING, unit_exc["code"], unit_exc["message"], line=i,
                          field=unit_exc["field"], detail=unit_exc.get("detail", {})))
        else:
            add(Check("line.quantity", UNKNOWN, BLOCKING, "INVALID_QUANTITY", "Quantity needs the product first",
                      line=i, field="quantity", blocked_by="line.product"))

        # The quote, the stated amount and the quantity they go with are read as the document states them.
        src = source_lines.get(i, {})      # {}: added by instruction, so the document states nothing for it
        q_status, q_text = _field(src.get("unit_price"))
        quote = _parse(q_text, parse_unit_price) if q_status == "present" else None
        a_status, a_text = _field(src.get("amount"))
        stated = _parse(a_text, parse_amount) if a_status == "present" else None
        s_qty_status, s_qty_text = _field(src.get("quantity"))
        qty = parse_quantity(s_qty_text) if s_qty_status == "present" else None
        s_unit = _field(src.get("unit"))[1]
        q_unit = quote_unit(product, s_unit, rl.get("order_unit"))

        price_check, order_line, basis = _price(i, sku, product, rl, base_qty, customer_id, facts, q_status, q_text,
                                                quote, stated, qty, src, q_unit, acceptance(payload, i))
        checks.extend(price_check)
        order_lines.append(order_line)
        if i in source_lines:
            doc_by_line[i] = DocLine(i, qty if qty is not None else Decimal(0), quote if qty is not None else None,
                                     stated, basis.qty_unit_size, basis.price_unit_size)

    # Document lines that are not in the order (cancelled by instruction): read as the document states them, with
    # the units of the product their own text resolves to, if any.
    for i, src in source_lines.items():
        if i not in doc_by_line:
            doc_by_line[i] = _document_only_line(ref, i, src, customer_id)
    doc_lines = [doc_by_line[i] for i in source_lines]

    # --- document arithmetic (TOTAL_MISMATCH, two steps) on the source view; the boundary of ADR 0018 ----------------
    s_status, s_text = _field(source.get("header", {}).get("stated_subtotal"))
    stated_subtotal = _parse(s_text, parse_amount) if s_status == "present" else None
    issues = check_document_arithmetic(doc_lines, stated_subtotal)
    by_line = {x.line: x for x in issues if x.line is not None}
    amounts = {ol["line"]: ol["line_amount"] for ol in order_lines}
    changed_lines = set()
    effective_ids = {i for i, _ in draft_lines(draft)}
    changed_lines |= effective_ids - set(source_lines)        # added to the order by instruction
    for dl in doc_lines:
        calc = document_line_amount(dl)
        confirmed = _last(instructions_on(payload, dl.line, {"amount"}))
        changed = _last(instructions_on(payload, dl.line, {"quantity", "unit"})) or acceptance(payload, dl.line)
        cancelled = removal(payload, dl.line) if dl.line not in effective_ids else None
        if confirmed or changed or cancelled:
            changed_lines.add(dl.line)
        if dl.line in by_line:
            x = by_line[dl.line]
            text = f"Stated line amount {x.stated} is not quantity x quoted price ({x.calculated})"
            if cancelled:
                # The customer cancelled the line: its stated amount no longer prices the order. The failure stays
                # visible as a warning, superseded by the removal, never erased.
                add(Check("line.arithmetic", FAIL, WARNING, "TOTAL_MISMATCH",
                          f"{text}; the line was removed from the order in revision {cancelled['revision']}",
                          line=dl.line, field="amount", observed=format_amount(x.stated),
                          expected=format_amount(x.calculated), detail={"superseded_by": _by(cancelled)}))
            elif confirmed:
                # Addressed: the failure stays visible as a warning, with what superseded it.
                add(Check("line.arithmetic", FAIL, WARNING, "TOTAL_MISMATCH",
                          f"{text}; superseded by the amount confirmed in revision {confirmed['revision']}",
                          line=dl.line, field="amount", observed=format_amount(x.stated),
                          expected=format_amount(x.calculated), detail={"superseded_by": _by(confirmed)}))
            else:
                # Never downgraded by an unrelated change: only a correction of this amount addresses it.
                add(Check("line.arithmetic", FAIL, BLOCKING, "TOTAL_MISMATCH", text, line=dl.line, field="amount",
                          observed=format_amount(x.stated), expected=format_amount(x.calculated)))
        elif dl.stated_amount is not None and calc is not None:
            add(Check("line.arithmetic", PASS, BLOCKING, "TOTAL_MISMATCH", "Stated line amount reconciles",
                      line=dl.line, field="amount", observed=format_amount(dl.stated_amount),
                      expected=format_amount(calc)))
            if changed and not confirmed:
                add(Check("line.stated_amount_obsolete", FAIL, WARNING, None,
                          f"The document's amount {format_amount(dl.stated_amount)} was for the order as written; "
                          f"revision {changed['revision']} changed it", line=dl.line, field="amount",
                          detail={"changed_by": _by(changed)}))
        if confirmed:
            checks.append(_confirmed("line.confirmed_amount", confirmed, amounts.get(dl.line), line=dl.line,
                                     fld="amount"))
    for i in sorted(effective_ids - set(source_lines)):
        # An amount the customer confirmed for a line they added is checked against the order like any other.
        confirmed = _last(instructions_on(payload, i, {"amount"}))
        if confirmed:
            checks.append(_confirmed("line.confirmed_amount", confirmed, amounts.get(i), line=i, fld="amount"))

    confirmed_total = _last(instructions_on(payload, None, {"stated_subtotal"}))
    header_issue = next((x for x in issues if x.line is None), None)
    if s_status == "missing":
        add(Check("order.subtotal_arithmetic", PASS, BLOCKING, "TOTAL_MISMATCH", "No subtotal stated",
                  field="stated_subtotal"))
    elif stated_subtotal is None:
        add(Check("order.subtotal_arithmetic", UNKNOWN, BLOCKING, "TOTAL_MISMATCH",
                  f"Stated subtotal is {s_status if s_status != 'present' else 'not a plain amount'}",
                  field="stated_subtotal", observed=s_text))
    else:
        verifiable = all(d.stated_amount is not None or document_line_amount(d) is not None for d in doc_lines)
        if header_issue is None:
            add(Check("order.subtotal_arithmetic", PASS, BLOCKING, "TOTAL_MISMATCH", "Stated subtotal reconciles",
                      field="stated_subtotal", observed=format_amount(stated_subtotal)))
            if changed_lines and not confirmed_total:
                add(Check("order.stated_subtotal_obsolete", FAIL, WARNING, None,
                          f"The document's subtotal {format_amount(stated_subtotal)} was for the order as written; "
                          f"lines {sorted(changed_lines)} changed since", field="stated_subtotal"))
        else:
            if not verifiable:
                outcome, text = UNKNOWN, "A line has neither a price nor an amount, so the stated subtotal cannot be " \
                                         "verified"
            else:
                outcome, text = FAIL, (f"Stated subtotal {header_issue.stated} differs from the stated lines "
                                       f"({header_issue.calculated}); look for omitted lines, units or arithmetic")
            if confirmed_total:
                add(Check("order.subtotal_arithmetic", outcome, WARNING, "TOTAL_MISMATCH",
                          f"{text}; superseded by the subtotal confirmed in revision {confirmed_total['revision']}",
                          field="stated_subtotal", observed=format_amount(stated_subtotal),
                          expected=None if outcome == UNKNOWN else format_amount(header_issue.calculated),
                          detail={"superseded_by": _by(confirmed_total)}))
            else:
                add(Check("order.subtotal_arithmetic", outcome, BLOCKING, "TOTAL_MISMATCH", text,
                          field="stated_subtotal", observed=format_amount(stated_subtotal),
                          expected=None if outcome == UNKNOWN else format_amount(header_issue.calculated)))
    priced = [ol for ol in order_lines if ol.get("line_amount") is not None]
    total = format_amount(subtotal(Decimal(ol["line_amount"]) for ol in priced)) \
        if order_lines and len(priced) == len(order_lines) else None
    if confirmed_total:
        checks.append(_confirmed("order.confirmed_subtotal", confirmed_total, total, line=None,
                                 fld="stated_subtotal"))

    # --- stock: repeated lines for one SKU are summed, each kept distinct (AT-13) -------------------------------
    draft_line = dict(draft_lines(draft))
    by_sku: dict[str, list[dict]] = {}
    for ln in resolution["lines"]:
        if ln.get("sku"):
            by_sku.setdefault(ln["sku"], []).append(ln)
    for sku in skus:
        lines = by_sku[sku]
        refs = [ln["line"] for ln in lines]
        floors = {ln["line"]: _missing_unit_floor(ref.product(sku), ln["line"], draft_line.get(ln["line"], {}),
                                                  res_exc)
                  for ln in lines if ln.get("base_qty") is None}
        have = None if facts.available is None else facts.available.get(sku)
        if floors and None not in floors.values() and have is not None:
            # Only the unit is missing on these lines: the smallest pack gives a floor (ADR 0044 decision 3).
            need = sum(ln["base_qty"] for ln in lines if ln.get("base_qty") is not None) + sum(floors.values())
            if need > have:
                add(Check("stock.available", FAIL, BLOCKING, "INSUFFICIENT_STOCK",
                          f"At least {need} {ref.product(sku).base_unit} needed across lines {refs}, whatever the "
                          f"unit; {have} available", sku=sku, lines=refs, observed=have, expected=need,
                          detail={"floor_lines": sorted(floors)}))
                continue
        if floors:
            add(Check("stock.available", UNKNOWN, BLOCKING, "INSUFFICIENT_STOCK",
                      "Stock needs every line's quantity first", sku=sku, lines=refs, blocked_by="line.quantity"))
            continue
        need = sum(ln["base_qty"] for ln in lines)
        have = None if facts.available is None else facts.available.get(sku)
        if have is None:
            add(Check("stock.available", UNKNOWN, BLOCKING, "VALIDATION_STALE",
                      f"No available-stock fact for {sku}", sku=sku, lines=refs, observed=None, expected=need))
        elif need > have:
            add(Check("stock.available", FAIL, BLOCKING, "INSUFFICIENT_STOCK",
                      f"{need} {lines[0]['base_unit']} needed across lines {refs}; {have} available", sku=sku,
                      lines=refs, observed=have, expected=need))
        else:
            add(Check("stock.available", PASS, BLOCKING, "INSUFFICIENT_STOCK", f"{need} of {have} available",
                      sku=sku, lines=refs, observed=have, expected=need))

    checks.extend(_freshness(ref, facts, validated_at))

    order = {"customer_id": customer_id, "po_number": po if _field(header.get("po_number"))[0] == "present" else None,
             "ship_to_address_id": address,
             "requested_date": requested.isoformat() if requested else None,
             "currency": "USD", "lines": order_lines, "subtotal": total}
    exceptions, warnings = _exceptions(checks)
    return Report(RULESET_VERSION, ref.version, dict(ref.versions), facts.meta(), validated_at.isoformat(),
                  complete=not facts.errors, approvable=not facts.errors and not any(c.blocks for c in checks),
                  checks=checks,
                  exceptions=exceptions, warnings=warnings, order=order)


def _missing_unit_floor(product: Product, line_no: int, line: dict, res_exc: list[dict]) -> int | None:
    """The fewest base units a line can need when only its unit is missing (ADR 0044 decision 3): its count times the
    product's smallest pack. None when the unit was written (a unit the catalog lacks may be smaller than the base
    unit), when the quantity is not a count, or when the unit is not the only thing missing."""
    excs = [e for e in res_exc if e["line"] == line_no]
    if [e["code"] for e in excs] != ["UNKNOWN_UNIT"] or excs[0].get("detail", {}).get("unit") is not None:
        return None
    status, text = _field(line.get("quantity"))
    qty = parse_quantity(text) if status == "present" else None
    if qty is None or qty <= 0:
        return None
    return math.ceil(Fraction(qty) * min(p.base_units for p in product.packaging))


def _document_only_line(ref: ReferenceSet, i: int, src: dict, customer_id: str | None) -> DocLine:
    """A line the document states that is not in the order, read for document arithmetic only."""
    q_status, q_text = _field(src.get("unit_price"))
    quote = _parse(q_text, parse_unit_price) if q_status == "present" else None
    a_status, a_text = _field(src.get("amount"))
    stated = _parse(a_text, parse_amount) if a_status == "present" else None
    s_qty_status, s_qty_text = _field(src.get("quantity"))
    qty = parse_quantity(s_qty_text) if s_qty_status == "present" else None
    res, _ = resolve_product(ref, i, src, customer_id)
    resolve_unit(ref, res, src, customer_id)
    product = ref.product(res.sku) if res.sku else None
    q_unit = quote_unit(product, _field(src.get("unit"))[1], res.order_unit)
    basis = _quote_basis(product, q_unit, qty, quote, stated, None)
    return DocLine(i, qty if qty is not None else Decimal(0), quote if qty is not None else None, stated,
                   basis.qty_unit_size, basis.price_unit_size)


def _last(items: list[dict]) -> dict | None:
    return items[-1] if items else None


def _by(c: dict) -> dict:
    """Who changed what, for a report: a correction or a price acceptance."""
    keys = ("op", "field", "basis", "value", "unit_price", "address_id", "revision", "actor", "reason")
    return {k: c.get(k) for k in keys if k in c}


def _confirmed(rule: str, c: dict, order_amount: str | None, *, line: int | None, fld: str) -> Check:
    """An amount the customer confirmed (an instruction on a stated amount or subtotal) must equal the order's."""
    value = _parse(c["value"], parse_amount)
    if order_amount is None or value is None:
        return Check(rule, UNKNOWN, BLOCKING, "TOTAL_MISMATCH", f"The confirmed amount {c['value']!r} cannot be "
                     "compared: the order has no calculated amount yet", line=line, field=fld, observed=c["value"])
    if within_tolerance(value, Decimal(order_amount)):
        return Check(rule, PASS, BLOCKING, "TOTAL_MISMATCH", f"Confirmed {format_amount(value)} equals the order",
                     line=line, field=fld, observed=format_amount(value), expected=order_amount)
    return Check(rule, FAIL, BLOCKING, "TOTAL_MISMATCH", f"Confirmed {format_amount(value)}, but the order comes to "
                 f"{order_amount}", line=line, field=fld, observed=format_amount(value), expected=order_amount)


def _candidates(f: dict | None) -> list[str]:
    return [c.get("value") for c in (f or {}).get("candidates", [])]


def _requested_date(f: dict | None, today: date, date_cues: dict | None) -> tuple[Check, date | None]:
    """The requested-date rule (validate-1.3, ADR 0036): a missing date is allowed only when the document states no
    delivery timing, or a reviewer recorded that none was requested. validate-1.7 (ADR 0043): nor when the model's own
    note on the field quotes timing (`note_timing`), a backstop behind the scan. A present date must read as a calendar
    date (harbor.dates); the order carries that date, never the text. Returns the check and the date for the order."""
    rule, fld = "header.requested_date", "requested_date"
    status, text = _field(f)
    if status == "missing":
        if f and f.get("source") in BASES:
            return Check(rule, PASS, BLOCKING, "REQUESTED_DATE_UNSUPPORTED",
                         "A reviewer recorded that no delivery date was requested", field=fld, evidence=_evidence(f),
                         detail={"decided_by": f.get("actor"), "revision": f.get("revision")}), None
        if date_cues and date_cues["cues"]:
            return Check(rule, UNKNOWN, BLOCKING, "REQUESTED_DATE_UNSUPPORTED",
                         "The document mentions delivery timing, but no requested date was read: enter the date, or "
                         "record that none was requested", field=fld,
                         evidence=[ev for cue in date_cues["cues"] for ev in cue["evidence"]],
                         detail={"cue_version": date_cues["version"], "cues": len(date_cues["cues"])}), None
        noted = note_timing(f.get("note") if f else None)
        if noted:   # validate-1.7 (ADR 0043): the model quoted timing in its own note but read no date
            return Check(rule, UNKNOWN, BLOCKING, "REQUESTED_DATE_UNSUPPORTED",
                         f"The extraction noted delivery timing ({noted!r}) but read no requested date: enter the "
                         "date, or record that none was requested", field=fld,
                         detail={"cue_version": CUE_VERSION, "model_note": f["note"], "quoted": noted}), None
        if date_cues is None:   # extracted before ADR 0036: there is no scan to consult
            return Check(rule, PASS, BLOCKING, "REQUESTED_DATE_UNSUPPORTED", "No requested date; it stays absent",
                         field=fld, detail={"cues": "not_computed"}), None
        return Check(rule, PASS, BLOCKING, "REQUESTED_DATE_UNSUPPORTED", "No requested date; it stays absent",
                     field=fld, detail={"cue_version": date_cues["version"], "cues": 0}), None
    if status == "contradictory":
        return Check(rule, FAIL, BLOCKING, "SOURCE_CONFLICT", "The sources give different requested dates",
                     field=fld, detail={"values": _candidates(f)}), None
    reading = read_requested_date(text) if status == "present" else None
    if reading is None or reading.date is None:
        return Check(rule, FAIL if status == "present" else UNKNOWN, BLOCKING, "REQUESTED_DATE_UNSUPPORTED",
                     f"Requested date {text or status!r} is not an unambiguous date; clarify", field=fld,
                     observed=text, evidence=_evidence(f), detail={"refused": reading.refused} if reading else {}), None
    parsed = reading.date
    detail = {"as_written": text, "date": parsed.isoformat(), "form": reading.form}
    if parsed < today:
        return Check(rule, FAIL, WARNING, "REQUESTED_DATE_UNSUPPORTED",
                     f"Requested date {parsed} is in the past; confirm with the customer", field=fld,
                     observed=str(parsed), expected=f">= {today}", evidence=_evidence(f), detail=detail), parsed
    return Check(rule, PASS, BLOCKING, "REQUESTED_DATE_UNSUPPORTED", f"Requested {parsed} (a request, not a promise)",
                 field=fld, observed=str(parsed), evidence=_evidence(f), detail=detail), parsed


def _charge(i: int, charge: dict) -> Check:
    _, label = _field(charge.get("label"))
    status, text = _field(charge.get("amount"))
    amount = _parse(text, parse_amount) if status == "present" else None
    name = label or f"charge {i}"
    detail = {"charge": name, "amount": text}
    if amount is None:
        return Check("charges.amount", UNKNOWN, BLOCKING, "UNSUPPORTED_TERMS",
                     f"{name}: amount is {status if status != 'present' else 'not a plain amount'}", field="charges",
                     sku=None, index=i, detail=detail, observed=text, evidence=_evidence(charge.get("amount")))
    if amount == 0:
        return Check("charges.amount", PASS, BLOCKING, "UNSUPPORTED_TERMS",
                     f"{name} {format_amount(amount)}: zero, kept as evidence", field="charges", index=i,
                     detail=detail,
                     observed=format_amount(amount), evidence=_evidence(charge.get("amount")))
    return Check("charges.amount", FAIL, BLOCKING, "UNSUPPORTED_TERMS",
                 f"{name} {format_amount(amount)}: only the merchandise subtotal is supported; obtain a revised "
                 "request or reject", field="charges", index=i,
                 detail={"charge": name, "amount": format_amount(amount)},
                 observed=format_amount(amount), expected="0.00", evidence=_evidence(charge.get("amount")))


def _price(i, sku, product, rl, base_qty, customer_id, facts: Facts, q_status, q_text, quote, stated, qty, line,
           quote_unit: str | None, accepted: dict | None) -> tuple[list[Check], dict, _Quote]:
    """Price one line. The quote is read in the unit the document wrote it in (`quote_unit`); the order is always
    priced at the customer's authoritative price. `accepted` is a reviewer's acceptance of that price in place of a
    conflicting quote (ADR 0018): it passes only while the live price still equals the price it was bound to."""
    order_line = {"line": i, "sku": sku, "order_unit": rl.get("order_unit"), "order_qty": rl.get("order_qty"),
                  "base_unit": rl.get("base_unit"), "base_qty": base_qty, "quoted_price": q_text,
                  "unit_price": None, "price_unit": None, "price_source": None, "line_amount": None}
    prereq = None if customer_id else "header.customer"
    prereq = prereq or (None if sku else "line.product") or (None if base_qty is not None else "line.quantity")
    if prereq:
        basis = _quote_basis(None, None, qty, quote, stated, None)
        return [Check("line.price", UNKNOWN, BLOCKING, "PRICE_MISMATCH", "Pricing needs the customer, product and "
                      "quantity first", line=i, field="unit_price", blocked_by=prereq)], order_line, basis
    fact = None if facts.prices is None else facts.prices.get(sku)
    if fact is None:
        return [Check("line.price", UNKNOWN, BLOCKING, "VALIDATION_STALE",
                      f"No current price for {customer_id} / {sku}", line=i, field="unit_price", sku=sku)], \
            order_line, _Quote("order_unit", 1, 1)
    if fact.price_unit != product.price_unit:
        return [Check("line.price", UNKNOWN, BLOCKING, "VALIDATION_STALE",
                      f"Price unit {fact.price_unit} differs from catalog {product.price_unit}", line=i,
                      field="unit_price", sku=sku, observed=fact.price_unit, expected=product.price_unit)], \
            order_line, _Quote("order_unit", 1, 1)

    authoritative = fact.unit_price
    amount = line_amount(authoritative, product.price_unit_size, base_qty)
    basis = _quote_basis(product, quote_unit, qty, quote, stated, authoritative)
    order_line.update(unit_price=format_price(authoritative), price_unit=product.price_unit,
                      line_amount=format_amount(amount))
    expected_quote = _expected_quote(authoritative, basis, product.pack(quote_unit).base_units,
                                     product.price_unit_size)
    expected_text = _price_text(expected_quote)
    ev = _evidence(line.get("unit_price"))
    per = quote_unit if basis.basis == "order_unit" else product.price_unit

    if q_status == "missing":
        order_line["price_source"] = "derived"
        return [Check("line.price", PASS, BLOCKING, "PRICE_MISMATCH",
                      f"No quote; authoritative {format_price(authoritative)} per {product.price_unit} used",
                      line=i, field="unit_price", sku=sku, expected=format_price(authoritative)),
                Check("line.price_derived", FAIL, WARNING, None,
                      f"System-derived price: {format_price(authoritative)} per {product.price_unit} "
                      "(the customer quoted none)", line=i, field="unit_price", sku=sku,
                      expected=format_price(authoritative))], order_line, basis
    if accepted is not None and not (quote is not None and _price_matches(quote, expected_quote)):
        bound = {"customer_id": customer_id, "sku": sku, "currency": "USD", "price_unit": fact.price_unit,
                 "unit_price": format_price(authoritative)}
        held = {k: accepted.get(k) for k in bound}
        if held == bound:
            order_line["price_source"] = "accepted_authoritative"
            return [Check("line.price", PASS, BLOCKING, "PRICE_MISMATCH",
                          f"Quoted {q_text or q_status!r}; the customer's price {format_price(authoritative)} per "
                          f"{product.price_unit} was accepted in revision {accepted['revision']}", line=i,
                          field="unit_price", sku=sku, observed=q_text, expected=format_price(authoritative),
                          evidence=ev, detail={"accepted": _by(accepted)}),
                    Check("line.price_accepted", FAIL, WARNING, None,
                          f"Authoritative price {format_price(authoritative)} per {product.price_unit} accepted in "
                          f"place of the quote {q_text or q_status!r}", line=i, field="unit_price", sku=sku)], \
                order_line, basis
        order_line["price_source"] = "authoritative"
        return [Check("line.price", FAIL, BLOCKING, "PRICE_MISMATCH",
                      f"The acceptance in revision {accepted['revision']} was for {held['unit_price']} per "
                      f"{held['price_unit']} ({held['sku']}); the customer's price is now "
                      f"{format_price(authoritative)} per {fact.price_unit}", line=i, field="unit_price", sku=sku,
                      observed=held, expected=bound, evidence=ev, detail={"accepted": _by(accepted)})], \
            order_line, basis
    if q_status == "contradictory":
        order_line["price_source"] = "authoritative"
        return [Check("line.price", FAIL, BLOCKING, "SOURCE_CONFLICT", "The sources give different prices",
                      line=i, field="unit_price", sku=sku, detail={"values": _candidates(line.get("unit_price"))})], \
            order_line, basis
    if quote is None:
        order_line["price_source"] = "authoritative"
        return [Check("line.price", UNKNOWN, BLOCKING, "PRICE_MISMATCH",
                      f"Quoted price {q_text or q_status!r} cannot be read", line=i, field="unit_price", sku=sku,
                      observed=q_text, evidence=ev)], order_line, basis
    if _price_matches(quote, expected_quote):
        order_line["price_source"] = "quoted"
        return [Check("line.price", PASS, BLOCKING, "PRICE_MISMATCH",
                      f"Quote {format_price(quote)} per {per} matches", line=i, field="unit_price", sku=sku,
                      observed=format_price(quote), expected=expected_text, evidence=ev,
                      detail={"quote_basis": basis.basis})], order_line, basis
    order_line["price_source"] = "authoritative"
    return [Check("line.price", FAIL, BLOCKING, "PRICE_MISMATCH",
                  f"Quoted {format_price(quote)} per {per}; the customer's price is {expected_text}. Record an "
                  "evidenced correction or acceptance of the authoritative price", line=i, field="unit_price",
                  sku=sku, observed=format_price(quote), expected=expected_text, evidence=ev,
                  detail={"quoted": format_price(quote), "authoritative": expected_text,
                          "quote_basis": basis.basis})], order_line, basis


def _freshness(ref: ReferenceSet, facts: Facts, validated_at: datetime) -> list[Check]:
    limit = int(ref.profile.model_extra["freshness"]["max_reference_age_seconds"])
    out = []
    failed = "; ".join(facts.errors)
    if facts.observed_at is None:
        out.append(Check("facts.freshness", UNKNOWN, BLOCKING, "VALIDATION_STALE",
                         f"No {facts.source} facts could be observed: {failed or 'no observation'}", field="facts",
                         detail={"errors": list(facts.errors)}))
    else:
        age = (validated_at - facts.observed_at).total_seconds()
        if age < 0:
            out.append(Check("facts.freshness", UNKNOWN, BLOCKING, "VALIDATION_STALE",
                             f"Facts are stamped {-age:.0f} s in the future; clocks disagree", field="facts",
                             observed=facts.observed_at.isoformat()))
        elif age > limit:
            out.append(Check("facts.freshness", FAIL, BLOCKING, "VALIDATION_STALE",
                             f"{facts.source} facts are {age:.0f} s old; the limit is {limit} s. Refresh and "
                             "revalidate", field="facts", observed=facts.observed_at.isoformat(),
                             expected=f"<= {limit} s"))
        else:
            out.append(Check("facts.freshness", PASS, BLOCKING, "VALIDATION_STALE", f"{age:.0f} s old",
                             field="facts", observed=facts.observed_at.isoformat(), expected=f"<= {limit} s"))
    differ = {k: (v, ref.versions[k]) for k, v in facts.versions.items() if k in ref.versions and ref.versions[k] != v}
    if differ:
        out.append(Check("facts.versions", FAIL, BLOCKING, "VALIDATION_STALE",
                         "Facts come from a different reference version than the revision: "
                         + ", ".join(f"{k} {a} vs {b}" for k, (a, b) in differ.items()), field="facts",
                         observed={k: a for k, (a, _) in differ.items()},
                         expected={k: b for k, (_, b) in differ.items()}))
    elif facts.errors:
        # A read that failed cannot vouch for its version: unknown, never a match by omission.
        out.append(Check("facts.versions", UNKNOWN, BLOCKING, "VALIDATION_STALE",
                         f"Fact versions cannot be confirmed: {failed}", field="facts",
                         observed=dict(facts.versions), detail={"errors": list(facts.errors)}))
    else:
        out.append(Check("facts.versions", PASS, BLOCKING, "VALIDATION_STALE", "Facts match the revision's "
                         "reference versions", field="facts", observed=dict(facts.versions)))
    return out


def _exceptions(checks: list[Check]) -> tuple[list[dict], list[dict]]:
    exceptions, warnings, seen = [], [], set()
    for c in checks:
        if c.outcome == PASS or c.blocked_by:
            continue
        if c.code is None:
            warnings.append({"rule": c.rule, "line": c.line, "field": c.field, "message": c.message})
            continue
        key = exception_key(c.code, c.rule, c.line, c.field, c.sku, c.index)
        if key in seen:
            continue
        seen.add(key)
        exceptions.append({"key": key, "code": c.code, "rule": c.rule, "severity": c.severity,
                           "outcome": c.outcome, "line": c.line, "field": c.field, "sku": c.sku, "index": c.index,
                           "lines": c.lines,
                           "message": c.message, "detail": c.detail, "evidence": c.evidence})
        if c.severity == WARNING:
            warnings.append({"rule": c.rule, "line": c.line, "field": c.field, "message": c.message})
    return exceptions, warnings
