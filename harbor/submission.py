"""The submission payload (PRD SU-02; RC1-747, ADR 0019): built from pinned inputs, hashed twice.

- The *business payload* is the order-1.0 content without `traceability`. The approval preview shows it and the
  approver confirms its SHA-256 (the business hash).
- The *command* is the business payload plus server-generated `traceability` {case_id, revision, approval_id}.
  Approval stores it and its SHA-256 (the command hash, which the ERP's receipt carries). RC1-748 sends the stored
  command as stored and never rebuilds it.

Everything here is a pure function of one revision, its report, the case's identity row and the reference version the
revision names. A relationship that does not hold refuses the build; nothing is filled in or guessed.
"""

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from harbor.hashing import canonical_json, sha256_json
from harbor.identity import normalize_po
from harbor.money import format_amount, parse_amount
from harbor.reference import ReferenceSet
from harbor.revisions import reference
from harbor.validation import RULESET_VERSION

SCHEMA_VERSION = "order-1.0"
XREF_VERSION = "xref-1"
XREF_PREFIX = "HOS-"
CURRENCY = "USD"

_AMOUNT = re.compile(r"^(0|[1-9]\d*)\.\d{2}$")
_UNIT_PRICE = re.compile(r"^(0|[1-9]\d*)\.\d{2}(\d?[1-9])?$")


class NotBuildable(Exception):
    """The inputs do not make an order-1.0 payload. `code` is INPUTS_INCONSISTENT or ORDER_INCOMPLETE."""

    def __init__(self, code: str, problems: list[str]):
        super().__init__(f"{code}: {'; '.join(problems)}")
        self.code, self.problems = code, problems


@dataclass(frozen=True)
class Inputs:
    """The rows a payload is built from, read in one transaction or snapshot."""
    case_id: str
    scope: str
    revision: dict    # id, number, payload_sha256, rule_versions
    report: dict      # id, revision_id, ruleset_version, reference_version, facts, report (json), report_sha256
    identity: dict | None   # the case_identities row


@dataclass(frozen=True)
class Business:
    payload: dict
    sha256: str
    dataset: str
    external_ref: str


def external_ref(scope: str, customer_id: str, po_normalized: str, po_norm_version: str) -> str:
    """The stable logical order reference: one per (scope, customer, normalized PO), encoding `xref-1`."""
    digest = sha256_json([XREF_VERSION, scope, customer_id, po_normalized, po_norm_version])
    return XREF_PREFIX + digest[:32].upper()


def canonical_quantity(text: str) -> str:
    """A quantity as the contract writes it: no exponent, no trailing zeros ('2.50' -> '2.5', '10' -> '10')."""
    d = Decimal(text)
    if not d.is_finite() or d <= 0:
        raise InvalidOperation(text)
    return format(d.normalize(), "f")


def reference_for(inputs: Inputs) -> ReferenceSet:
    """The reference version the revision names, never a hard-coded one."""
    return reference(inputs.revision["rule_versions"]["reference"])


def check(inputs: Inputs) -> list[str]:
    """How the pinned inputs fail to belong together. Empty means they agree."""
    rev, rep, ident = inputs.revision, inputs.report, inputs.identity
    problems = []
    if rep["revision_id"] != rev["id"]:
        problems.append(f"report {rep['id']} checked revision id {rep['revision_id']}, not {rev['id']}")
    ref_version = rev["rule_versions"].get("reference")
    if rep["reference_version"] != ref_version:
        problems.append(f"report uses reference {rep['reference_version']}, the revision {ref_version}")
    if rep["ruleset_version"] != RULESET_VERSION:
        problems.append(f"report uses ruleset {rep['ruleset_version']}, current is {RULESET_VERSION}")
    facts = rep["facts"] or {}
    if facts.get("source") != "erp":
        problems.append(f"facts came from {facts.get('source')!r}, not the ERP")
    if not (facts.get("detail") or {}).get("dataset"):
        problems.append("the facts name no ERP dataset")
    order = rep["report"]["order"]
    if ident is None:
        problems.append("the case has no business identity")
    else:
        if ident["revision_id"] != rev["id"]:
            problems.append(f"identity was computed on revision id {ident['revision_id']}, not {rev['id']}")
        if ident["role"] != "logical":
            problems.append(f"the case is {ident['role']} for its identity, not the logical case")
        if ident["scope"] != inputs.scope:
            problems.append("identity scope differs from the case scope")
        if ident["customer_id"] != order.get("customer_id"):
            problems.append(f"report customer {order.get('customer_id')} differs from identity {ident['customer_id']}")
        po = order.get("po_number")
        if po is None or normalize_po(po) != ident["po_normalized"]:
            problems.append(f"report PO {po!r} does not normalize to identity PO {ident['po_normalized']!r}")
    return problems


def build_business(inputs: Inputs, *, reuse_external_ref: str | None = None) -> Business:
    """The order-1.0 business payload (no traceability) and its hash. `reuse_external_ref` is the reference stored on
    an earlier intent for the same identity: a replacement keeps it (SU-07)."""
    problems = check(inputs)
    if problems:
        raise NotBuildable("INPUTS_INCONSISTENT", problems)
    ref = reference_for(inputs)
    ident, order = inputs.identity, inputs.report["report"]["order"]
    dataset = inputs.report["facts"]["detail"]["dataset"]
    incomplete = []

    try:
        customer = ref.customer(order["customer_id"])
    except StopIteration:
        raise NotBuildable("INPUTS_INCONSISTENT", [f"customer {order['customer_id']} is not in reference "
                                                   f"{ref.version}"]) from None
    address = next((a for a in customer.addresses if a.id == order.get("ship_to_address_id")), None)
    if address is None:
        incomplete.append(f"ship-to {order.get('ship_to_address_id')!r} is not an address of {customer.id}")
    if order.get("currency") != CURRENCY:
        incomplete.append(f"currency {order.get('currency')!r} is not {CURRENCY}")

    lines, amounts = [], []
    if not order.get("lines"):
        incomplete.append("the order has no lines")
    for ol in order.get("lines") or []:
        missing = [k for k in ("sku", "order_unit", "order_qty", "base_qty", "price_unit", "unit_price",
                               "line_amount") if ol.get(k) in (None, "")]
        if missing:
            incomplete.append(f"line {ol.get('line')}: no {', '.join(missing)}")
            continue
        try:
            quantity = canonical_quantity(str(ol["order_qty"]))
        except (InvalidOperation, ValueError):
            incomplete.append(f"line {ol['line']}: quantity {ol['order_qty']!r} is not a positive decimal")
            continue
        if not _UNIT_PRICE.match(ol["unit_price"]) or not _AMOUNT.match(ol["line_amount"]):
            incomplete.append(f"line {ol['line']}: price or amount is not canonical")
            continue
        if not isinstance(ol["base_qty"], int) or ol["base_qty"] <= 0:
            incomplete.append(f"line {ol['line']}: base quantity {ol['base_qty']!r} is not a positive integer")
            continue
        lines.append({"line_ref": f"L{ol['line']}", "sku": ol["sku"], "unit": ol["order_unit"],
                      "quantity": quantity, "base_quantity": ol["base_qty"], "price_unit": ol["price_unit"],
                      "unit_price": ol["unit_price"], "amount": ol["line_amount"]})
        amounts.append(parse_amount(ol["line_amount"]))
    if not incomplete:
        total = format_amount(sum(amounts, Decimal("0")))
        if order.get("subtotal") != total:
            incomplete.append(f"subtotal {order.get('subtotal')!r} is not the sum of the line amounts {total}")
    if incomplete:
        raise NotBuildable("ORDER_INCOMPLETE", incomplete)

    xref = reuse_external_ref or external_ref(inputs.scope, ident["customer_id"], ident["po_normalized"],
                                              ident["po_norm_version"])
    payload = {
        "schema_version": SCHEMA_VERSION, "dataset": dataset, "external_ref": xref,
        "customer_id": customer.id,
        "po_reference": {"original": ident["po_original"], "normalized": ident["po_normalized"]},
        "ship_to": {"address_id": address.id, "lines": list(address.lines), "city": address.city,
                    "state": address.state, "postal_code": address.postal_code},
        "requested_date": order.get("requested_date"),
        "currency": CURRENCY, "lines": lines, "subtotal": order["subtotal"],
    }
    return Business(payload, sha256_json(payload), dataset, xref)


def command(business: dict, *, case_id: str, revision: int, approval_id: str) -> dict:
    """The command RC1-748 sends: the business payload plus server-generated traceability (SU-02)."""
    if "traceability" in business:
        raise ValueError("a business payload carries no traceability")
    return {**business, "traceability": {"case_id": str(case_id), "revision": revision,
                                         "approval_id": str(approval_id)}}


def business_of(cmd: dict) -> dict:
    """The business payload inside a stored command: everything but traceability."""
    return {k: v for k, v in cmd.items() if k != "traceability"}


def canonical_bytes(payload: dict) -> bytes:
    return canonical_json(payload).encode()
