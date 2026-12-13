"""Customer and product resolution (RC1-743; PRD EX-04, EX-05, EX-06; AT-06..08).

Deterministic and model-free. It turns an extraction draft into identified catalog records, or explains why it
cannot, and it never picks for the reviewer:

- **Customer (EX-04).** An explicit account number or a configured name/alias in the document identifies the
  customer. A sender domain only narrows: it resolves a customer when the document also names one of that
  customer's ship-to addresses, never on its own. Conflicting signals, or none, leave CUSTOMER_UNRESOLVED, and an
  unresolved customer blocks customer item codes and customer aliases (and, downstream, pricing and approval).
- **Product (EX-05).** Lookups run in a fixed order and the first that answers wins: exact catalog SKU, the
  customer's item code (string equality: leading zeros count), the customer's alias, a catalog alias, then a
  bounded text search over active products. Only a text search whose every word matches exactly one product,
  with at least two words and no unrecognized item code, resolves on its own. Everything else is a candidate
  list with the reason each candidate is on it.
- **Discontinued items (EX-05/06).** Never selected and never substituted. A code that names one becomes
  AMBIGUOUS_PRODUCT with the item and its replacement shown, so a revised customer request decides.
- **Units (EX-06).** A unit means only what the selected product's packaging says. With the product unresolved,
  a unit some candidate lacks is UNKNOWN_UNIT: there is no universal "case".
  With no unit written, only the customer's item mapping or a written pack count ("500 ct") supplies one; otherwise
  UNKNOWN_UNIT (PRD 3.1). The quantity is checked first and on every line (ADR 0044).
- **Selections (AT-08).** Any later choice, by a reviewer or a ranking call, must name an active SKU from the
  supplied candidates. Anything else is refused (`check_selection`).

Nothing here writes reference data: a case-specific choice never becomes a reusable alias.
"""

import re
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation

from harbor.draft_views import lines as draft_lines
from harbor.reference import Customer, Product, ReferenceSet, normalize_text
from harbor.units import QuantityError, normalize

RESOLVER_VERSION = "resolve-0.4"   # 0.4: pack count names the unit, quantity checked first (ADR 0044)
MAX_CANDIDATES = 8
MIN_WORDS_FOR_TEXT_MATCH = 2

_TOKEN = re.compile(r"[a-z0-9]+(?:[.x/][a-z0-9]+)*")
_STOP = frozenset("a an and the of for to in on with please usual our some more pack box case each per".split())
_NUMBER_WORDS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
    "seventeen eighteen nineteen twenty".split())}
_NUMBER_WORDS["dozen"] = 12
# One multiplication marker before or after a number: "x3", "3 x", "×3". Not "3x5". Same forms as the field
# scorer (score-fields-2); tests/test_quantity_parity.py keeps the two in step (ADR 0038).
_QTY_MARKER = (re.compile(r"[x×]\s*(\d+(?:\.\d+)?)"), re.compile(r"(\d+(?:\.\d+)?)\s*[x×]"))
# A pack count written in a line's description, "500 ct", "500 count", "500-count" (ADR 0044 decision 1).
_PACK_COUNT = re.compile(r"\b(\d{1,3}(?:,\d{3})*|\d+)(?:\s*|-)(?:ct|count)\b", re.IGNORECASE)


def singular(word: str) -> str:
    if len(word) <= 3 or word.endswith("ss"):
        return word
    if word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith(("ches", "shes", "xes", "sses")):
        return word[:-2]
    return word[:-1] if word.endswith("s") else word


def words(text: str) -> list[str]:
    return [singular(t) for t in _TOKEN.findall(text.casefold())]


def content_words(text: str) -> set[str]:
    return {w for w in words(text) if w not in _STOP}


def _phrase_in(phrase: str, text: str) -> bool:
    """Whole-word containment of phrase in text, after the same normalization."""
    p, t = " ".join(words(phrase)), " ".join(words(text))
    return bool(p) and f" {p} " in f" {t} "


def _value(f: dict | None) -> str | None:
    """A draft field's value, only when it is present (not missing, ambiguous, unverified...)."""
    if f and f.get("status") == "present" and f.get("value") and f["value"].strip():
        return f["value"].strip()
    return None


def _evidence(f: dict | None) -> list[dict]:
    return list(f.get("evidence", [])) if f else []


@dataclass(frozen=True)
class Reason:
    rule: str        # which lookup produced it, e.g. customer_item_code, catalog_text
    detail: str      # plain-language explanation shown to the reviewer
    evidence: list[dict] = field(default_factory=list)


@dataclass
class CandidateOut:
    id: str
    reasons: list[Reason]
    status: str = "active"   # active | discontinued


@dataclass
class ExceptionOut:
    code: str
    line: int | None
    field: str
    message: str
    detail: dict = field(default_factory=dict)


@dataclass
class CustomerResolution:
    status: str                       # resolved | selected | unresolved
    customer_id: str | None
    candidates: list[CandidateOut]
    ship_to_address_id: str | None
    reasons: list[Reason]


@dataclass
class LineResolution:
    line: int
    status: str                       # resolved | selected | ambiguous | unresolved
    sku: str | None
    candidates: list[CandidateOut]
    reasons: list[Reason]
    order_unit: str | None = None
    order_qty: str | None = None
    base_unit: str | None = None
    base_qty: int | None = None


@dataclass
class Resolution:
    resolver_version: str
    reference_version: str
    reference_versions: dict[str, str]
    customer: CustomerResolution
    lines: list[LineResolution]
    exceptions: list[ExceptionOut]

    def to_json(self) -> dict:
        return asdict(self)


# --- customer ------------------------------------------------------------------------------------------------------

def _address_match(cust: Customer, ship_to: str) -> list[str]:
    """Address ids of cust that the ship-to text names: its ship-to code, its street line with its postal code,
    or all words of its label."""
    text_words = content_words(ship_to)
    hits = []
    for adr in cust.addresses:
        if adr.ship_to_ref and _phrase_in(adr.ship_to_ref, ship_to):
            hits.append(adr.id)
            continue
        if _phrase_in(adr.lines[-1], ship_to) and _phrase_in(adr.postal_code, ship_to):
            hits.append(adr.id)
            continue
        label = content_words(adr.label) - {"office"}
        if label and label <= text_words:
            hits.append(adr.id)
    return hits


def resolve_customer(ref: ReferenceSet, draft: dict, sender_addresses: list[str] = ()) -> CustomerResolution:
    header = draft.get("header", {})
    account, name, ship_to = (_value(header.get(k)) for k in ("buyer_account", "buyer_name", "ship_to"))
    strong: dict[str, list[Reason]] = {}
    for cust in ref.customers:
        if account and normalize_text(account) == normalize_text(cust.account_number):
            strong.setdefault(cust.id, []).append(
                Reason("account_number", f"Account number {account} is {cust.name}'s",
                       _evidence(header.get("buyer_account"))))
        if name:
            hit = next((n for n in [cust.name, *cust.aliases] if normalize_text(n) == normalize_text(name)), None)
            if hit:
                strong.setdefault(cust.id, []).append(
                    Reason("customer_alias", f"Buyer name {name!r} is a configured name of {cust.name}",
                           _evidence(header.get("buyer_name"))))

    domains = {a.rsplit("@", 1)[-1].casefold().strip(" >") for a in sender_addresses if "@" in a}
    by_domain = {c.id for c in ref.customers if domains & {d.casefold() for d in c.sender_domains}}

    def address_for(cust: Customer) -> str | None:
        hits = _address_match(cust, ship_to) if ship_to else []
        return hits[0] if len(hits) == 1 else None

    if len(strong) == 1:
        cid = next(iter(strong))
        return CustomerResolution("resolved", cid, [], address_for(ref.customer(cid)), strong[cid])
    if len(strong) > 1:
        return CustomerResolution("unresolved", None, [CandidateOut(c, r) for c, r in sorted(strong.items())], None,
                                  [Reason("conflict", "The document names more than one customer")])

    # No explicit identifier. A sender domain plus a ship-to address of that same customer is enough; either
    # alone is not.
    candidates = []
    for cid in sorted(by_domain):
        cust = ref.customer(cid)
        reasons = [Reason("sender_domain", f"Sent from {', '.join(sorted(domains))}, a {cust.name} domain "
                                           "(narrows only, never proof)")]
        adr = address_for(cust)
        if adr:
            reasons.append(Reason("ship_to_address", f"Ship-to {ship_to!r} is {cust.name}'s address {adr}",
                                  _evidence(header.get("ship_to"))))
        candidates.append((CandidateOut(cid, reasons), adr))
    confirmed = [(c, adr) for c, adr in candidates if adr]
    if len(confirmed) == 1:
        c, adr = confirmed[0]
        return CustomerResolution("resolved", c.id, [], adr, c.reasons)
    return CustomerResolution("unresolved", None, [c for c, _ in candidates], None,
                              [Reason("insufficient", "No account number or configured customer name in the "
                                                      "document" + ("; sender domain alone is not proof"
                                                                    if candidates else ""))])


# --- products ------------------------------------------------------------------------------------------------------

def _catalog_index(ref: ReferenceSet) -> dict[str, set[str]]:
    return {p.sku: content_words(f"{p.description} {p.category} {' '.join(p.aliases)}") for p in ref.products}


def text_candidates(ref: ReferenceSet, text: str, evidence: list[dict] = ()
                    ) -> tuple[list[CandidateOut], list[CandidateOut], bool]:
    """Bounded catalog search. Returns (active candidates, discontinued matches, every-word match)."""
    query = content_words(text)
    if not query:
        return [], [], False
    index = _catalog_index(ref)
    scored = []
    for p in ref.products:
        shared = query & index[p.sku]
        if shared:
            scored.append((len(shared) == len(query), len(shared), p, shared))
    scored.sort(key=lambda s: (not s[0], -s[1], s[2].sku))
    full = [s for s in scored if s[0]]
    pool = full if full else scored
    out_active, out_disc = [], []
    for every, n, p, shared in pool:
        why = (f"every word of {text!r} is in the catalog description" if every
               else f"{n} of {len(query)} words of {text!r} match: {', '.join(sorted(shared))}")
        cand = CandidateOut(p.sku, [Reason("catalog_text", why, list(evidence))], p.status)
        (out_active if p.status == "active" else out_disc).append(cand)
    return out_active[:MAX_CANDIDATES], out_disc, bool(full)


def _discontinued(line_no: int, p: Product, reason: Reason) -> tuple[LineResolution, ExceptionOut]:
    res = LineResolution(line_no, "ambiguous", None,
                         [CandidateOut(p.sku, [reason], "discontinued"),
                          CandidateOut(p.replaced_by, [Reason("replacement",
                                                              f"Catalog replacement for discontinued {p.sku}")])],
                         [reason])
    exc = ExceptionOut("AMBIGUOUS_PRODUCT", line_no, "sku",
                       f"{p.sku} is discontinued; v1 does not substitute {p.replaced_by} without a revised "
                       "customer request",
                       {"reason": "discontinued", "discontinued_sku": p.sku, "replaced_by": p.replaced_by})
    return res, exc


def resolve_product(ref: ReferenceSet, line_no: int, line: dict, customer_id: str | None
                    ) -> tuple[LineResolution, list[ExceptionOut]]:
    code, desc = _value(line.get("item_code")), _value(line.get("description"))
    code_ev, desc_ev = _evidence(line.get("item_code")), _evidence(line.get("description"))
    skus = {p.sku: p for p in ref.products}
    excs: list[ExceptionOut] = []

    def found(p: Product, reason: Reason) -> tuple[LineResolution, list[ExceptionOut]]:
        if p.status != "active":
            res, exc = _discontinued(line_no, p, reason)
            return res, [exc]
        return LineResolution(line_no, "resolved", p.sku, [], [reason]), []

    # 1. exact catalog SKU
    if code and code.upper() in skus:
        return found(skus[code.upper()], Reason("exact_sku", f"Item code {code} is a catalog SKU", code_ev))
    # 2. the customer's own item code (exact string: leading zeros are significant)
    if code and customer_id:
        item = next((i for i in ref.customer_items if i.customer_id == customer_id and i.ref == code), None)
        if item:
            return found(skus[item.sku], Reason("customer_item_code",
                                                f"{code} is this customer's code for {item.sku}", code_ev))
    # 3. the customer's alias, then 4. a catalog alias, matched as whole words in the description
    if desc:
        if customer_id:
            hits = {a.sku for a in ref.customer_aliases if a.customer_id == customer_id and _phrase_in(a.alias, desc)}
            if len(hits) == 1:
                sku = hits.pop()
                return found(skus[sku], Reason("customer_alias", f"{desc!r} is this customer's alias for {sku}",
                                               desc_ev))
        hits = {p.sku for p in ref.products for a in p.aliases if _phrase_in(a, desc)}
        if len(hits) == 1:
            sku = hits.pop()
            return found(skus[sku], Reason("catalog_alias", f"{desc!r} is a catalog alias of {sku}", desc_ev))

    # 5. bounded text search
    blocked = []
    if code:
        why = ("not a catalog SKU or a code of this customer" if customer_id
               else "not a catalog SKU, and customer codes need a resolved customer")
        blocked.append(Reason("unrecognized_code", f"Item code {code} is {why}", code_ev))
    active, disc, every = text_candidates(ref, desc, desc_ev) if desc else ([], [], False)
    enough_words = len(content_words(desc or "")) >= MIN_WORDS_FOR_TEXT_MATCH
    if every and len(active) == 1 and not disc and not blocked and enough_words:
        c = active[0]
        return LineResolution(line_no, "resolved", c.id, [], list(c.reasons)), []
    reasons = blocked + ([Reason("discontinued_excluded",
                                 f"Discontinued {', '.join(d.id for d in disc)} matched and is never selected "
                                 "automatically")] if disc else [])
    if not active:
        msg = "No catalog item matches" if desc or code else "No item code or description to match"
        excs.append(ExceptionOut("AMBIGUOUS_PRODUCT", line_no, "sku", msg, {"reason": "no_match"}))
        return LineResolution(line_no, "unresolved", None, [], reasons), excs
    excs.append(ExceptionOut("AMBIGUOUS_PRODUCT", line_no, "sku",
                             f"{len(active)} catalog items could match; choose one with evidence",
                             {"reason": "multiple_candidates" if len(active) > 1 else "unconfirmed_match",
                              "candidates": [c.id for c in active]}))
    return LineResolution(line_no, "ambiguous", None, active, reasons), excs


# --- units and quantities ------------------------------------------------------------------------------------------

def parse_quantity(text: str | None) -> Decimal | None:
    if text is None:
        return None
    t = text.strip().casefold().replace(",", "")
    m = _QTY_MARKER[0].fullmatch(t) or _QTY_MARKER[1].fullmatch(t)
    t = m.group(1) if m else t
    if t in _NUMBER_WORDS:
        return Decimal(_NUMBER_WORDS[t])
    try:
        return Decimal(t)
    except InvalidOperation:
        return None


def quote_unit(product: Product | None, written: str | None, order_unit: str | None) -> str | None:
    """The unit a line's quoted price is written against: the unit the document wrote, when the product defines it,
    else the line's order unit (RC1-746). An instruction can change the order unit; it never rewrites the quote."""
    return (pack_unit(product, written) if product and written else None) or order_unit


def pack_unit(product: Product, written: str) -> str | None:
    """The product's packaging unit that a written unit names, or None."""
    for form in (written, singular(written.casefold())):
        pack = product.pack(form)
        if pack:
            return pack.unit
    return None


def check_quantity(line_no: int, field: dict | None) -> tuple[Decimal | None, ExceptionOut | None]:
    """The product-independent part of a quantity (ADR 0044 decision 4): one positive number. Checked on every line,
    resolved or not, before the unit. A contradictory quantity is the validator's SOURCE_CONFLICT, not this."""
    status = (field or {}).get("status")
    if status == "contradictory":
        return None, None
    text = _value(field)
    if text is None:
        return None, ExceptionOut("INVALID_QUANTITY", line_no, "quantity", "No single quantity given",
                                  {"quantity": None, "status": status})
    qty = parse_quantity(text)
    if qty is None:
        return None, ExceptionOut("INVALID_QUANTITY", line_no, "quantity", f"Quantity {text!r} is not a number",
                                  {"quantity": text})
    if qty <= 0:
        return None, ExceptionOut("INVALID_QUANTITY", line_no, "quantity", f"quantity {qty} is not positive",
                                  {"quantity": text})
    return qty, None


def pack_count_unit(product: Product, description: str | None) -> tuple[str | None, int | None]:
    """The packaging unit a written pack count names ("500 ct", ADR 0044 decision 1), and the count. The unit is None
    when there is no count, or when it matches no packaging row or more than one."""
    m = _PACK_COUNT.search(description or "")
    if not m:
        return None, None
    n = int(m.group(1).replace(",", ""))
    rows = [p for p in product.packaging if p.base_units == n]
    return (rows[0].unit if len(rows) == 1 else None), n


def resolve_unit(ref: ReferenceSet, res: LineResolution, line: dict, customer_id: str | None) -> list[ExceptionOut]:
    """A line's unit and quantity (EX-06, ADR 0044). The quantity is checked first and on every line; both blockers
    are raised when both fail, so one customer question can settle them."""
    written = _value(line.get("unit"))
    unit_ev = _evidence(line.get("unit"))
    qty, qty_exc = check_quantity(res.line, line.get("quantity"))
    excs = [qty_exc] if qty_exc else []
    if res.sku is None:
        # No product yet: a unit is only "known" if every candidate defines it (AT-07).
        lacking = [c.id for c in res.candidates if c.status == "active" and written
                   and pack_unit(ref.product(c.id), written) is None]
        if lacking:
            excs.append(ExceptionOut("UNKNOWN_UNIT", res.line, "unit",
                                     f"{written!r} is not a packaging unit of {', '.join(lacking)}",
                                     {"unit": written, "lacking": lacking}))
        return excs
    product = ref.product(res.sku)
    unit = pack_unit(product, written) if written else None
    if written and unit is None:
        return excs + [ExceptionOut("UNKNOWN_UNIT", res.line, "unit",
                                    f"{product.sku} has no packaging unit {written!r}", {"unit": written})]
    if unit is None:   # no unit written: the customer's item mapping, or a written pack count, may supply one
        code = _value(line.get("item_code"))
        item = next((i for i in ref.customer_items if customer_id and i.customer_id == customer_id
                     and i.ref == code), None)
        desc = _value(line.get("description"))
        if item is not None:
            unit = item.unit
            res.reasons.append(Reason("customer_item_unit", f"Unit {unit} from this customer's item {code}"))
        else:
            unit, count = pack_count_unit(product, desc)
            if unit is None:
                why = (f"No unit given, and {count} ct is not one packaging of {product.sku}" if count
                       else "No unit given")
                return excs + [ExceptionOut("UNKNOWN_UNIT", res.line, "unit", why,
                                            {"unit": None, **({"count": count} if count else {})})]
            res.reasons.append(Reason("pack_count", f"{count} ct is {product.sku}'s {unit} of {count}",
                                      _evidence(line.get("description"))))
    else:
        res.reasons.append(Reason("packaging", f"{written!r} is {product.sku}'s {unit}", unit_ev))
    res.order_unit = unit
    if qty is None:
        return excs
    try:
        n = normalize(product, unit, qty, ref.profile.quantity.max_base_units_per_line)
    except QuantityError as err:
        return [ExceptionOut(err.code, res.line, "quantity", str(err), {"quantity": _value(line.get("quantity"))})]
    res.order_qty, res.base_unit, res.base_qty = str(n.order_qty), n.base_unit, n.base_qty
    return []


# --- the whole draft -----------------------------------------------------------------------------------------------

def resolve(ref: ReferenceSet, draft: dict, sender_addresses: list[str] = (),
            selections: list[dict] = ()) -> Resolution:
    """Resolve a draft (the effective view, RC1-746). `selections` are case-specific reviewer choices (EX-04/06): a
    customer, a ship-to address of that customer, or a product per line. Each must still be valid against what the
    resolver offers, or SelectionRefused is raised. They never become aliases.

    A product choice names one of the line's candidates (AT-08). With `override`, a reviewer may instead name any
    active catalog SKU, also on a line that resolved on its own: a wrong automatic match must be correctable. A
    discontinued item is refused either way; replacing one needs a revised customer request."""
    by_kind = {"customer": [s for s in selections if s["kind"] == "customer"],
               "address": [s for s in selections if s["kind"] == "address"],
               "product": {s["line"]: s for s in selections if s["kind"] == "product"}}
    line_ids = {lid for lid, _ in draft_lines(draft)}
    for line_no in by_kind["product"]:
        if line_no not in line_ids:
            raise SelectionRefused("NO_SUCH_LINE", f"the draft has no line {line_no}")
    customer = resolve_customer(ref, draft, sender_addresses)
    if by_kind["customer"]:
        choice = by_kind["customer"][-1]
        cust = next((c for c in ref.customers if c.id == choice["customer_id"]), None)
        if cust is None:
            raise SelectionRefused("UNKNOWN_CUSTOMER", "customer_id is not in the customer directory")
        ship_to = _value(draft.get("header", {}).get("ship_to"))
        hits = _address_match(cust, ship_to) if ship_to else []
        customer = CustomerResolution("selected", cust.id, customer.candidates, hits[0] if len(hits) == 1 else None,
                                      [_selection_reason(choice)])
    if by_kind["address"]:
        choice = by_kind["address"][-1]
        if customer.customer_id is None:
            raise SelectionRefused("NEEDS_CUSTOMER", "choose the customer before its ship-to address")
        cust = ref.customer(customer.customer_id)
        if choice["address_id"] not in {a.id for a in cust.addresses}:
            raise SelectionRefused("NOT_CUSTOMERS_ADDRESS",
                                   f"{choice['address_id']!r} is not an approved address of {cust.name}")
        customer.ship_to_address_id = choice["address_id"]
        customer.reasons.append(_selection_reason(choice))
    excs: list[ExceptionOut] = []
    if customer.customer_id is None:
        excs.append(ExceptionOut("CUSTOMER_UNRESOLVED", None, "customer",
                                 "Customer identity is not established; pricing and approval are blocked",
                                 {"candidates": [c.id for c in customer.candidates]}))
    lines = []
    for i, line in draft_lines(draft):
        res, line_excs = resolve_product(ref, i, line, customer.customer_id)
        choice = by_kind["product"].get(i)
        if choice is not None:
            if choice.get("override"):
                check_override(ref, choice["sku"])
            elif res.status == "resolved":
                raise SelectionRefused("ALREADY_RESOLVED", f"line {i} already resolves to {res.sku}; "
                                                           "an override must say so")
            else:
                check_selection(ref, res, choice["sku"])
            res.status, res.sku = "selected", choice["sku"]
            res.order_unit = res.order_qty = res.base_unit = res.base_qty = None
            res.reasons.append(_selection_reason(choice))
            line_excs = [e for e in line_excs if e.code != "AMBIGUOUS_PRODUCT"]
        line_excs += resolve_unit(ref, res, line, customer.customer_id)
        lines.append(res)
        excs += line_excs
    return Resolution(RESOLVER_VERSION, ref.version, dict(ref.versions), customer, lines, excs)


def _selection_reason(choice: dict) -> Reason:
    evidence = choice["evidence"]
    items = [{"note": evidence}] if isinstance(evidence, str) else list(evidence)
    rule = "reviewer_override" if choice.get("override") else "reviewer_selection"
    return Reason(rule, f"Selected for this case only: {choice['reason']}", items)


class SelectionRefused(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code


def check_selection(ref: ReferenceSet, line: LineResolution | dict, sku: str) -> Product:
    """AT-08: a choice must be an active catalog SKU from the candidates supplied for that line."""
    candidates = line.candidates if isinstance(line, LineResolution) else line["candidates"]
    offered = {(c.id if isinstance(c, CandidateOut) else c["id"]) for c in candidates}
    product = next((p for p in ref.products if p.sku == sku), None)
    if product is None:
        raise SelectionRefused("UNKNOWN_SKU", f"sku is not in catalog {ref.versions['catalog']}")
    if sku not in offered:
        raise SelectionRefused("NOT_A_CANDIDATE", f"{sku} was not among the candidates supplied for this line")
    if product.status != "active":
        raise SelectionRefused("DISCONTINUED", f"{sku} is discontinued and cannot be ordered")
    return product


def check_override(ref: ReferenceSet, sku: str) -> Product:
    """A reviewer's override (RC1-746): any active catalog SKU, never a discontinued one."""
    product = next((p for p in ref.products if p.sku == sku), None)
    if product is None:
        raise SelectionRefused("UNKNOWN_SKU", f"sku is not in catalog {ref.versions['catalog']}")
    if product.status != "active":
        raise SelectionRefused("DISCONTINUED", f"{sku} is discontinued; replacing it needs a revised customer request")
    return product
