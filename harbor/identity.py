"""Business identity, repeats and amendments (RC1-745; PRD IN-07, AP-05, section 5.4; AT-14/15).

Two kinds of identity, kept apart:

- **Artifact identity** is the SHA-256 of an original within the distributor's scope. Identical bytes reuse the
  existing case at intake (harbor.intake.service): no case, no job, no model spend.
- **Business identity** is (scope, resolved customer, normalized PO). It needs a resolved customer, so it is computed
  from a revision, not at intake, and again on every revision, because a reviewer may resolve or correct the
  customer later. Without a resolved customer nothing is matched, so a PO alone never links two cases.

The first case to claim an identity is its logical case. A later case with the same identity is compared with the
logical case's current revision:

- different original PO strings that normalize the same: a PO collision, reviewed, never merged (takes precedence);
- every material term equal and verified: a repeat. The later case closes as `linked_repeat` and its deliveries
  count on the logical case. Quantities never add up, because a linked case can never be approved;
- otherwise: a possible amendment, which blocks both cases until a reviewer decides (RC1-761, harbor.link_decisions).
  After submission it is an external amendment: the logical case, its receipt and its status are left alone.

A reviewer's decision closes the secondary (`linked_closed`, identity role `closed`, still attached to its logical case
for history) or, for a proven repeat, makes it `linked_repeat`. A confirmed collision ("the same PO, written
differently") binds to the case pair and the two PO strings as they were: while neither string changes, the pair is
compared by content instead of flagged again; a third case, or a changed string, needs its own decision.

The validation report stays a pure function of one revision (ADR 0015): these blockers depend on other cases and on
time, so they live here and are read by approval (RC1-747), not written into reports.

Locking protocol (shared with approval, RC1-747):
1. Lock your own case row with `FOR NO KEY UPDATE` (an UPDATE of `cases.status` takes the same lock). Not `FOR UPDATE`:
   inserting a link or an identity row runs foreign-key checks that take `KEY SHARE` on the *other* case's row, and a
   `FOR UPDATE` holder there, waiting for an identity lock we hold, would deadlock (found by the customer-correction
   race test).
2. Take the transaction-scoped advisory lock of every identity key you read or change, in sorted order.
3. Only then read or write `case_identities`. Never lock another case's row.
Identity rows change only under their key's lock, and approval takes the same key lock before it reads the blockers,
so a link and an approval cannot interleave: whichever takes the key first, the other sees its result.
"""

import unicodedata
from dataclasses import dataclass
from functools import cache

import psycopg
from psycopg.types.json import Jsonb

from harbor.dates import read_requested_date
from harbor.draft_views import effective_view, source_view
from harbor.draft_views import lines as draft_lines
from harbor.hashing import canonical_json, sha256_json
from harbor.money import MoneyError, parse_amount, parse_decimal, parse_unit_price
from harbor.reference import load_reference
from harbor.resolution import quote_unit
from harbor.states import transition
from harbor.validation import money_text

PO_NORM_VERSION = "po-norm-1"
TERMS_VERSION = "terms-4"
SERVICE_ACTOR = "service:identity"

_CURRENCY_USD = {"USD", "$", "US$", "USD$", "US DOLLARS", "DOLLARS"}
_STATES = ("present", "missing")        # the only field states that can be compared; anything else is a gap
_RESOLVED_LINES = ("resolved", "selected")

# Case states (migrations 0007, 0010). A frozen case holds an open submission intent: it keeps the PO's reservation
# and takes no revision until the intent is reconciled (submission_hold included: RC1-748).
FROZEN = ("approved", "submitting", "outcome_unknown", "submission_hold")
SUBMITTED = "submitted"
CLOSED = ("rejected", "submission_rejected", "linked_repeat", "linked_closed")

BLOCKING_LINKS = {"possible_amendment": "POSSIBLE_AMENDMENT", "external_amendment": "POSSIBLE_AMENDMENT",
                  "po_collision": "PO_MISSING_OR_COLLISION"}


# --- PO normalization ------------------------------------------------------------------------------------------------

def normalize_po(text: str) -> str:
    """po-norm-1 (IN-07): trim, Unicode NFKC, case-fold, one space for each run of internal whitespace. Punctuation and
    leading zeros are kept: 'PO-000451' and 'PO 000451' and 'PO-451' are three different POs."""
    folded = unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", text).casefold())
    return " ".join(folded.split())


@dataclass(frozen=True)
class Key:
    scope: str
    customer_id: str
    po_normalized: str
    # The dataset epoch (RC1-774, ADR 0031 section 10): a PO is one logical order within one epoch. The advisory lock
    # stays (scope, customer, PO): keys of two epochs share it, which is safe (one lock, sorted the same way).
    epoch: int = 1

    def lock_id(self) -> str:
        return canonical_json(["identity", self.scope, self.customer_id, self.po_normalized, self.epoch])


def _present(f: dict | None) -> str | None:
    if f and f.get("status") == "present" and f.get("value") and str(f["value"]).strip():
        return str(f["value"]).strip()
    return None


def identity_of(scope: str, payload: dict, epoch: int = 1) -> tuple[Key | None, dict]:
    """The business identity a revision claims, and what it is made of. None without a resolved customer and a PO
    that is plainly present (not missing, ambiguous, contradictory or unverified)."""
    customer = payload["resolution"]["customer"]
    customer_id = customer["customer_id"] if customer["status"] in ("resolved", "selected") else None
    po = _present(effective_view(payload).get("header", {}).get("po_number"))
    parts = {"customer_id": customer_id, "po_original": po,
             "po_normalized": normalize_po(po) if po else None, "po_norm_version": PO_NORM_VERSION}
    if not customer_id or not po:
        return None, parts
    return Key(scope, customer_id, parts["po_normalized"], epoch), parts


# --- material terms --------------------------------------------------------------------------------------------------

def _canonical(d) -> str:
    """'31.350', '31.35' and '$31.35' all become '31.35'; '100.00' becomes '100' (never '1E+2')."""
    return format(d.normalize(), "f")


def _decimal(text: str, parser) -> str | None:
    try:
        return _canonical(parser(money_text(text)))
    except (MoneyError, ArithmeticError, ValueError):
        return None


def _qty(text: str) -> str | None:
    try:
        return _canonical(parse_decimal(text, max_places=6, field="quantity"))
    except (MoneyError, ArithmeticError, ValueError):
        return None


@cache
def _reference(version: str):
    return load_reference(version)


def material_terms(payload: dict) -> dict:
    """Everything a resend must repeat to be the same order (terms-4), split into:

    - `terms`: canonical values compared for equality: customer, PO as written, resolved ship-to, requested date (a
      calendar date when it reads as one, terms-3), stated subtotal, currency, every charge, and per line the
      resolved SKU, order unit and quantity, the quoted price as a canonical decimal with its currency and the unit
      the document wrote it in (terms-2), the stated amount, and any accepted authoritative price with its binding
      (terms-2, RC1-746). Each source field carries its state, so 'missing' and 'present' differ. Lines and charges
      are multisets: reordering is not a change.
    - `gaps`: why equality cannot be established (an unresolved customer, ship-to or line, or a field that is
      ambiguous, contradictory, unreadable, unverified or unparseable). With any gap, nothing is a proven repeat.
    - `wording`: the original text and evidence, kept for the reviewer and never compared.
    """
    draft, res = effective_view(payload), payload["resolution"]   # the order, corrections applied (ADR 0018)
    source_lines = dict(draft_lines(source_view(payload)))         # what the document wrote, for the quote's unit
    accepted = {a["line"]: a for a in payload.get("acceptances", [])}
    ref = _reference(res["reference_version"])
    header = draft.get("header", {})
    gaps: list[str] = []
    wording: dict = {"header": {}, "lines": [], "charges": []}

    def state(name: str, f: dict | None, where: str) -> tuple[str, str | None]:
        status = (f or {}).get("status", "missing")
        value = _present(f)
        if status == "present" and value is None:
            status = "missing"
        if status not in _STATES:
            gaps.append(f"{where}: {status}")
        if where == "header":
            wording["header"][name] = {"status": status, "value": value, "evidence": (f or {}).get("evidence", [])}
        return status, value

    cust = res["customer"]
    if cust["status"] not in ("resolved", "selected"):
        gaps.append("customer unresolved")
    if not cust.get("ship_to_address_id"):
        gaps.append("ship-to unresolved")

    po_state, po = state("po_number", header.get("po_number"), "header")
    rd_state, rd = state("requested_date", header.get("requested_date"), "header")
    if rd_state == "present" and (when := read_requested_date(rd).date) is not None:
        rd = when.isoformat()   # terms-3: "January 17, 2027" and "2027-01-17" are the same request (ADR 0036);
                                # terms-4: ordinal words too ("June first, 2027", ADR 0043)
    if any(sel["kind"] == "address" for sel in payload.get("selections", [])) and cust.get("ship_to_address_id"):
        # An evidenced address selection settles the ship-to, even over conflicting evidence (RC1-746).
        st_state = "selected"
        wording["header"]["ship_to"] = {"status": "selected", "value": cust["ship_to_address_id"],
                                        "evidence": (header.get("ship_to") or {}).get("evidence", [])}
    else:
        st_state, _ = state("ship_to", header.get("ship_to"), "header")
    sub_state, sub = state("stated_subtotal", header.get("stated_subtotal"), "header")
    cur_state, cur = state("currency", header.get("currency"), "header")
    currency = "USD" if cur_state == "missing" or (cur and cur.upper() in _CURRENCY_USD) else (cur or "").upper()
    subtotal = None
    if sub_state == "present":
        subtotal = _decimal(sub, parse_amount)
        if subtotal is None:
            gaps.append(f"stated subtotal unparseable: {sub!r}")

    charges = []
    for i, ch in enumerate(draft.get("charges", []), start=1):
        lab_state, label = state("label", ch.get("label"), f"charge {i} label")
        amt_state, amount = state("amount", ch.get("amount"), f"charge {i} amount")
        canonical = _decimal(amount, parse_amount) if amount else None
        if amount and canonical is None:
            gaps.append(f"charge {i} amount unparseable: {amount!r}")
        charges.append({"label": (lab_state, " ".join(label.casefold().split()) if label else None),
                        "amount": (amt_state, canonical)})
        wording["charges"].append({"label": label, "amount": amount,
                                   "evidence": [*ch.get("label", {}).get("evidence", []),
                                                *ch.get("amount", {}).get("evidence", [])]})

    by_line = {ln["line"]: ln for ln in res["lines"]}
    lines = []
    for i, ln in draft_lines(draft):
        r = by_line.get(i, {})
        if r.get("status") not in _RESOLVED_LINES or not r.get("sku") or not r.get("order_unit"):
            gaps.append(f"line {i}: product or unit unresolved")
        f = {k: ln.get(k) for k in ("quantity", "unit", "unit_price", "amount")}
        qty_state, qty_text = state("quantity", f["quantity"], f"line {i} quantity")
        state("unit", f["unit"], f"line {i} unit")
        price_state, price = state("unit_price", f["unit_price"], f"line {i} unit_price")
        amt_state, amount = state("amount", f["amount"], f"line {i} amount")
        qty = r.get("order_qty") or (_qty(qty_text) if qty_text else None)
        if qty_state != "present" or qty is None:
            gaps.append(f"line {i}: quantity not established")
        price_c = _decimal(price, parse_unit_price) if price else None
        amount_c = _decimal(amount, parse_amount) if amount else None
        if price and price_c is None:
            gaps.append(f"line {i} unit_price unparseable: {price!r}")
        if amount and amount_c is None:
            gaps.append(f"line {i} amount unparseable: {amount!r}")
        product = ref.product(r["sku"]) if r.get("sku") else None
        per = quote_unit(product, _present(source_lines.get(i, {}).get("unit")), r.get("order_unit"))
        a = accepted.get(i)
        lines.append({"sku": r.get("sku"), "order_unit": r.get("order_unit"),
                      "quantity": _qty(qty) if qty else None,
                      "unit_price": {"state": price_state, "amount": price_c, "currency": currency, "per": per},
                      "amount": {"state": amt_state, "amount": amount_c, "currency": currency},
                      "accepted": None if a is None else {
                          "customer_id": a["customer_id"], "sku": a["sku"], "currency": a["currency"],
                          "price_unit": a["price_unit"], "unit_price": _decimal(a["unit_price"], parse_unit_price)}})
        wording["lines"].append({"line": i, **{k: (v or {}).get("value") for k, v in f.items()},
                                 "item_code": (ln.get("item_code") or {}).get("value"),
                                 "description": (ln.get("description") or {}).get("value"),
                                 "evidence": [e for v in f.values() for e in (v or {}).get("evidence", [])]})

    terms = {
        "version": TERMS_VERSION,
        "customer_id": cust.get("customer_id"),
        "po": (po_state, po),
        "ship_to": (st_state, cust.get("ship_to_address_id")),
        "requested_date": (rd_state, rd),
        "stated_subtotal": (sub_state, subtotal),
        "currency": (cur_state, currency),
        "charges": sorted(charges, key=canonical_json),
        "lines": sorted(lines, key=canonical_json),
    }
    return {"terms": terms, "terms_sha256": sha256_json(terms), "gaps": gaps, "wording": wording}


def compare(mine: dict, theirs: dict) -> dict:
    """Is `mine` a proven repeat of `theirs`? Equal terms and no gaps on either side; otherwise the differing terms."""
    a, b = mine["terms"], theirs["terms"]
    diff = sorted(k for k in a if canonical_json(a[k]) != canonical_json(b.get(k)))
    gaps = {"this": mine["gaps"], "logical": theirs["gaps"]}
    provable = not mine["gaps"] and not theirs["gaps"]
    return {"repeat": provable and not diff, "provable": provable, "differs": diff, "gaps": gaps}


# --- the freeze (AP-05) ----------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Refusal:
    status: int
    code: str
    message: str


def revision_refusal(case_status: str) -> Refusal | None:
    """Whether a case in this state may take a new revision. None means it may.

    The freeze starts when approval commits the submission intent (`approved`), before any job is queued, and holds
    while submitting or while the outcome is unknown. A submitted order is changed only by an external amendment
    process. A rejected case is not revisable here: a reviewer rejection and a definitive ERP rejection need their own
    reopen paths, and reopening after an ERP rejection needs proof that the earlier attempt cannot create an order.
    """
    if case_status == "draft_ready":
        return None
    if case_status in FROZEN:
        return Refusal(409, "CASE_FROZEN", f"This case is {case_status}; it cannot change until its submission is "
                                           "reconciled.")
    if case_status == SUBMITTED:
        return Refusal(422, "EXTERNAL_AMENDMENT_REQUIRED", "This order was submitted. Changes to a confirmed order "
                                                           "go through the external amendment process (v1).")
    if case_status == "rejected":
        return Refusal(409, "CASE_REJECTED", "This case was rejected and cannot be revised.")
    if case_status == "submission_rejected":
        return Refusal(409, "REOPEN_REQUIRES_PROOF", "The ERP rejected this submission. Reopening needs proof that "
                                                     "the earlier attempt cannot create an order.")
    if case_status == "linked_repeat":
        return Refusal(409, "CASE_IS_REPEAT", "This case is a repeat delivery of another case; revise that case.")
    if case_status == "linked_closed":
        return Refusal(409, "CASE_LINK_CLOSED", "This case was closed by a decision on its link to another case; "
                                                "revise that case.")
    return Refusal(409, "NO_DRAFT", "This case has no draft to revise.")


# --- locks and rows --------------------------------------------------------------------------------------------------

def lock_keys(conn: psycopg.Connection, keys) -> None:
    """Transaction-scoped advisory locks for identity keys, in sorted order (no deadlock among lockers). The lock is
    taken by the database function `identity_xact_lock` (migration 0012), which the triggers that guard conflicts,
    reopenings, intents and dispatches call too, so application code and triggers serialize on the same lock."""
    for k in sorted({k for k in keys if k is not None}, key=Key.lock_id):
        lock_identity(conn, k.scope, k.customer_id, k.po_normalized)


def lock_identity(conn: psycopg.Connection, scope: str, customer_id: str, po_normalized: str) -> None:
    """One identity key's lock (RC1-767). Take it last: after the job, intent and case rows you hold."""
    conn.execute("SELECT identity_xact_lock(%s, %s, %s)", (scope, customer_id, po_normalized))


def _row_key(row: dict | None) -> Key | None:
    if not row or not row["customer_id"] or not row["po_normalized"]:
        return None
    return Key(row["scope"], row["customer_id"], row["po_normalized"], row["dataset_epoch"])


def _identity(conn, case_id: str, lock: bool = False) -> dict | None:
    return conn.execute("SELECT * FROM case_identities WHERE case_id = %s" + (" FOR UPDATE" if lock else ""),
                        (case_id,)).fetchone()


def _current_revision(conn, case_id: str) -> dict | None:
    return conn.execute("SELECT id, number, payload FROM revisions WHERE case_id = %s ORDER BY number DESC LIMIT 1",
                        (case_id,)).fetchone()


def _write_identity(conn, case_id: str, scope: str, parts: dict, revision_id: int, role: str,
                    logical_case_id: str | None) -> None:
    conn.execute(
        "INSERT INTO case_identities (case_id, scope, customer_id, po_original, po_normalized, po_norm_version, "
        "revision_id, role, logical_case_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (case_id) DO UPDATE SET customer_id = EXCLUDED.customer_id, po_original = EXCLUDED.po_original, "
        "po_normalized = EXCLUDED.po_normalized, po_norm_version = EXCLUDED.po_norm_version, "
        "revision_id = EXCLUDED.revision_id, role = EXCLUDED.role, logical_case_id = EXCLUDED.logical_case_id, "
        "updated_at = now()",
        (case_id, scope, parts["customer_id"], parts["po_original"], parts["po_normalized"], parts["po_norm_version"],
         revision_id, role, logical_case_id))


def _set_role(conn, case_id: str, role: str, logical_case_id: str | None) -> None:
    conn.execute("UPDATE case_identities SET role = %s, logical_case_id = %s, updated_at = now() WHERE case_id = %s",
                 (role, logical_case_id, case_id))


def _link(conn, *, case_id: str, logical_case_id: str, kind: str, case_revision_id: int | None,
          logical_revision_id: int | None, detail: dict, actor: str, confirms: int | None = None) -> int:
    return conn.execute(
        "INSERT INTO case_links (case_id, logical_case_id, kind, case_revision_id, logical_revision_id, detail, "
        "created_by, confirms_decision_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (case_id, logical_case_id, kind, case_revision_id, logical_revision_id, Jsonb(detail), actor,
         confirms)).fetchone()["id"]


def same_po_ruling(conn, case_id: str, logical_case_id: str, po_this: str | None, po_logical: str | None) -> int | None:
    """The reviewer's confirmation that this pair's two PO strings are the same PO (RC1-761), if one binds them: made
    on a collision link between exactly these two cases, when they wrote exactly these strings. Not an alias: a third
    case, or either string changed, is not covered."""
    row = conn.execute(
        "SELECT d.id FROM case_link_decisions d JOIN case_links l ON l.id = d.link_id "
        "WHERE d.decision = 'confirm_same_po' AND d.case_id = %s AND d.logical_case_id = %s "
        "AND l.detail -> 'po' ->> 'this' = %s AND l.detail -> 'po' ->> 'logical' = %s ORDER BY d.id DESC LIMIT 1",
        (case_id, logical_case_id, po_this, po_logical)).fetchone()
    return None if row is None else row["id"]


def collision_precedents(conn, scope: str, epoch: int, customer_id: str, po_normalized: str) -> list[dict]:
    """Earlier collision rulings on this customer's normalized PO, shown to the reviewer of a new collision. They are
    precedent only: each binds its own pair (ADR 0024)."""
    rows = conn.execute(
        "SELECT d.id, d.decision, d.case_id, d.logical_case_id, l.detail -> 'po' AS po FROM case_link_decisions d "
        "JOIN case_links l ON l.id = d.link_id JOIN case_identities ci ON ci.case_id = d.case_id "
        "WHERE l.kind = 'po_collision' AND d.scope = %s AND ci.dataset_epoch = %s AND ci.customer_id = %s "
        "AND ci.po_normalized = %s ORDER BY d.id", (scope, epoch, customer_id, po_normalized)).fetchall()
    return [{"decision_id": r["id"], "decision": r["decision"], "case_id": str(r["case_id"]),
             "logical_case_id": str(r["logical_case_id"]), "po": {"this": r["po"]["this"],
                                                                  "logical": r["po"]["logical"]}} for r in rows]


# --- reconciliation --------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Outcome:
    role: str                     # none | logical | linked | repeat (released only by harbor.rejection)
    logical_case_id: str | None
    link_kind: str | None

    @property
    def repeat(self) -> bool:
        return self.role == "repeat"


def _classify(conn, *, case_id: str, revision: dict, parts: dict, owner: dict, actor: str,
              confirms: int | None = None) -> tuple[str, int]:
    """Compare this case's revision with the logical case's current one and record the link. `confirms` is the
    confirm_same_po decision this comparison carries out (RC1-761); otherwise a ruling binding this pair and these
    two PO strings is looked up, and without one a differently written PO is a collision."""
    owner_rev = _current_revision(conn, owner["case_id"])
    owner_status = conn.execute("SELECT status FROM cases WHERE id = %s", (owner["case_id"],)).fetchone()["status"]
    mine, theirs = material_terms(revision["payload"]), material_terms(owner_rev["payload"])
    respelled = parts["po_original"] != owner["po_original"]
    ruling = confirms
    precedents: list[dict] = []
    if respelled and ruling is None:
        ruling = same_po_ruling(conn, case_id, owner["case_id"], parts["po_original"], owner["po_original"])
        if ruling is None:
            precedents = collision_precedents(conn, owner["scope"], owner["dataset_epoch"], owner["customer_id"],
                                              owner["po_normalized"])
    compared = mine
    if respelled and ruling is not None:
        # The reviewer ruled these two spellings the same PO: the spelling is not a change of content. Every other
        # term, the PO's state included, is compared as usual. The recorded terms stay as extracted; the terms
        # actually compared are recorded beside them with their own hash.
        terms = {**mine["terms"], "po": (mine["terms"]["po"][0], theirs["terms"]["po"][1])}
        compared = {**mine, "terms": terms, "terms_sha256": sha256_json(terms)}
    cmp = compare(compared, theirs)
    if respelled and ruling is None:
        kind = "po_collision"
    elif cmp["repeat"]:
        kind = "repeat_content"
    elif owner_status == SUBMITTED:
        kind = "external_amendment"
    else:
        kind = "possible_amendment"
    detail = {"terms_version": TERMS_VERSION, "po_norm_version": PO_NORM_VERSION,
              "po": {"this": parts["po_original"], "logical": owner["po_original"],
                     "normalized": parts["po_normalized"]},
              "logical_status": owner_status, "logical_frozen": owner_status in FROZEN, "comparison": cmp,
              **({"same_po_ruling": ruling, "po_compared_as": "ruled_same"} if respelled and ruling is not None
                 else {}),
              **({"precedents": precedents} if precedents else {}),
              "this": {"terms_sha256": mine["terms_sha256"], "terms": mine["terms"], "wording": mine["wording"],
                       **({"compared": {"terms_sha256": compared["terms_sha256"], "terms": compared["terms"]}}
                          if compared is not mine else {})},
              "logical": {"terms_sha256": theirs["terms_sha256"], "terms": theirs["terms"],
                          "wording": theirs["wording"]}}
    link_id = _link(conn, case_id=case_id, logical_case_id=owner["case_id"], kind=kind,
                    case_revision_id=revision["id"], logical_revision_id=owner_rev["id"], detail=detail, actor=actor,
                    confirms=confirms)
    return kind, link_id


def _promote(conn, key: Key, actor: str, reason: str = "the logical case left this identity; this case took it "
                                                            "over") -> dict:
    """The logical case left `key`: the earliest open linked case takes it over, the rest are compared again. Returns
    the new owner, its `released` link and the links of the cases compared again (empty when no case was linked)."""
    rows = conn.execute(
        "SELECT ci.* FROM case_identities ci JOIN cases c ON c.id = ci.case_id WHERE ci.scope = %s "
        "AND ci.dataset_epoch = %s AND ci.customer_id = %s AND ci.po_normalized = %s AND ci.role = 'linked' "
        "AND c.status <> ALL(%s) ORDER BY c.received_at, c.id FOR UPDATE OF ci",
        (key.scope, key.epoch, key.customer_id, key.po_normalized, list(CLOSED))).fetchall()
    if not rows:
        return {"promoted_case_id": None, "promotion_link_id": None, "recompared": []}
    owner, rest = rows[0], rows[1:]
    old = owner["logical_case_id"]
    _set_role(conn, owner["case_id"], "logical", None)
    link_id = _link(conn, case_id=owner["case_id"], logical_case_id=old, kind="released",
                    case_revision_id=owner["revision_id"], logical_revision_id=None, detail={"reason": reason},
                    actor=actor)
    recompared = []
    for row in rest:
        rev = _current_revision(conn, row["case_id"])
        _set_role(conn, row["case_id"], "linked", owner["case_id"])
        _, compared = _classify(conn, case_id=row["case_id"], revision=rev, parts=row,
                                owner={**owner, "case_id": owner["case_id"]}, actor=actor)
        recompared.append(compared)
    return {"promoted_case_id": str(owner["case_id"]), "promotion_link_id": link_id, "recompared": recompared}


def release(conn: psycopg.Connection, case_id: str, actor: str) -> dict:
    """A reviewer rejected this case (RC1-764, ADR 0023): it gives up its business identity. The caller holds this
    case's row lock (FOR NO KEY UPDATE) and, before it, the case's job rows; this takes the identity key last.

    - logical: the case is `released`, and the earliest open linked case takes the PO over (`_promote`), the rest
      compared again with it;
    - linked: the case is `released` and records a `released` link to the logical case it was compared with;
    - none, or no identity (a pre-draft hold): nothing to release.
    The released row keeps its customer and PO for history; it owns nothing and points at nothing. Returns what was
    done, for the rejection record (ids only, no document values)."""
    before = _identity(conn, case_id)
    key = _row_key(before)
    out = {"role_before": None if before is None else before["role"],
           "key": None if key is None else {"customer_id": key.customer_id, "po_normalized": key.po_normalized},
           "released_link_id": None, "promoted_case_id": None, "promotion_link_id": None, "recompared": []}
    if before is None or before["role"] in ("none", "released"):
        return out
    lock_keys(conn, [key])
    before = _identity(conn, case_id, lock=True)
    out["role_before"] = before["role"]
    if before["role"] == "logical":
        _set_role(conn, case_id, "released", None)
        out.update(_promote(conn, key, actor, "the logical case was rejected; this case took the PO over"))
    elif before["role"] == "linked":
        out["released_link_id"] = _link(conn, case_id=case_id, logical_case_id=before["logical_case_id"],
                                        kind="released", case_revision_id=before["revision_id"],
                                        logical_revision_id=None, detail={"reason": "this case was rejected"},
                                        actor=actor)
        _set_role(conn, case_id, "released", None)
    else:   # a repeat is linked_repeat, never rejectable
        raise RuntimeError(f"case {case_id} has identity role {before['role']}; it cannot be released")
    return out


def reconcile(conn: psycopg.Connection, case_id: str, revision: dict, actor: str = SERVICE_ACTOR) -> Outcome:
    """Inside the transaction that wrote `revision` (id, payload), with this case's row already locked (FOR NO KEY
    UPDATE, see the protocol above): assign the
    business identity it claims and record how it relates to the logical case for that identity."""
    case = conn.execute("SELECT scope, dataset_epoch FROM cases WHERE id = %s", (case_id,)).fetchone()
    key, parts = identity_of(case["scope"], revision["payload"], case["dataset_epoch"])
    before = _identity(conn, case_id)
    old_key = _row_key(before)
    lock_keys(conn, [old_key, key])
    before = _identity(conn, case_id, lock=True)
    was_logical = before is not None and before["role"] == "logical"

    if key is None:
        _write_identity(conn, case_id, case["scope"], parts, revision["id"], "none", None)
        if before is not None and before["role"] == "linked":
            _link(conn, case_id=case_id, logical_case_id=before["logical_case_id"], kind="released",
                  case_revision_id=revision["id"], logical_revision_id=None,
                  detail={"reason": "customer or PO no longer established"}, actor=actor)
        if was_logical:
            _promote(conn, old_key, actor)
        return Outcome("none", None, None)

    if was_logical and old_key == key:
        _write_identity(conn, case_id, case["scope"], parts, revision["id"], "logical", None)
        _recompare_linked(conn, case_id, actor)
        return Outcome("logical", None, None)

    owner = conn.execute(
        "SELECT * FROM case_identities WHERE scope = %s AND dataset_epoch = %s AND customer_id = %s "
        "AND po_normalized = %s AND role = 'logical' AND case_id <> %s FOR UPDATE",
        (key.scope, key.epoch, key.customer_id, key.po_normalized, case_id)).fetchone()
    if owner is None:
        _write_identity(conn, case_id, case["scope"], parts, revision["id"], "logical", None)
        if before is not None and before["role"] == "linked":
            _link(conn, case_id=case_id, logical_case_id=before["logical_case_id"], kind="released",
                  case_revision_id=revision["id"], logical_revision_id=None,
                  detail={"reason": "identity changed; this case now owns its own"}, actor=actor)
        if was_logical and old_key is not None:
            _promote(conn, old_key, actor)
        return Outcome("logical", None, None)

    kind, _ = _classify(conn, case_id=case_id, revision=revision, parts=parts, owner=owner, actor=actor)
    role = "repeat" if kind == "repeat_content" else "linked"
    _write_identity(conn, case_id, case["scope"], parts, revision["id"], role, owner["case_id"])
    if role == "repeat":
        transition(conn, case_id, "linked_repeat", actor=actor, reason="proven repeat of the logical case",
                   ref={"logical_case_id": str(owner["case_id"])}, expect_from=("draft_ready",))
    if was_logical and old_key is not None and old_key != key:
        _promote(conn, old_key, actor)
    return Outcome(role, owner["case_id"], kind)


def _recompare_linked(conn, logical_case_id: str, actor: str) -> None:
    """The logical case has a new revision: compare every open linked case with it again. Their case rows are not
    touched (the protocol never locks another case's row), so a now-equal one stays linked and blocked, with a
    repeat_content link that no longer blocks the logical case, until a reviewer closes it (close_repeat, RC1-761)."""
    owner = _identity(conn, logical_case_id)
    rows = conn.execute(
        "SELECT ci.* FROM case_identities ci JOIN cases c ON c.id = ci.case_id WHERE ci.logical_case_id = %s "
        "AND ci.role = 'linked' AND c.status <> ALL(%s) ORDER BY c.received_at, c.id",
        (logical_case_id, list(CLOSED))).fetchall()
    for row in rows:
        rev = _current_revision(conn, row["case_id"])
        _classify(conn, case_id=row["case_id"], revision=rev, parts=row, owner=owner, actor=actor)


# --- approval blockers -----------------------------------------------------------------------------------------------

def _latest_link(conn, case_id: str) -> dict | None:
    return conn.execute(
        "SELECT l.*, d.id AS decision_id, d.decision, d.actor AS decision_actor, d.reason AS decision_reason, "
        "d.created_at AS decided_at FROM case_links l LEFT JOIN case_link_decisions d "
        "ON d.link_id = l.id WHERE l.case_id = %s ORDER BY l.id DESC LIMIT 1", (case_id,)).fetchone()


def _blocker(code: str, rule: str, other: str | None, message: str, link: dict | None) -> dict:
    other = str(other) if other else None
    return {"key": sha256_json([code, rule, other]), "code": code, "rule": rule, "severity": "blocking",
            "other_case_id": other, "message": message,
            "link_id": link["id"] if link else None, "link_kind": link["kind"] if link else None,
            "revisions": None if not link else {"this": link["case_revision_id"],
                                                "logical": link["logical_revision_id"]}}


def blockers(conn: psycopg.Connection, case_id: str, *, lock: bool = False) -> list[dict]:
    """Identity blockers on approving this case. With lock=True (approval, RC1-747) the identity key is locked first,
    so no link can be created or changed for it until the approving transaction ends. The caller must already hold
    this case's row lock (FOR NO KEY UPDATE)."""
    ident = _identity(conn, case_id)
    if lock:
        lock_keys(conn, [_row_key(ident)])
        ident = _identity(conn, case_id)
    if ident is not None and ident["role"] in ("released", "closed"):   # rejected (RC1-764) or decided (RC1-761)
        return []
    if ident is None or ident["role"] == "none":
        return [_blocker("PO_MISSING_OR_COLLISION", "identity.unassigned", None,
                         "No business identity yet: the customer and the PO must both be established.", None)]
    if ident["role"] in ("linked", "repeat"):
        link = _latest_link(conn, case_id)
        code = BLOCKING_LINKS.get(link["kind"], "PO_MISSING_OR_COLLISION") if link else "PO_MISSING_OR_COLLISION"
        return [_blocker(code, f"identity.{link['kind'] if link else 'secondary'}", ident["logical_case_id"],
                         "Another case is the logical order for this customer and PO; this case cannot create a "
                         "second order.", link)]
    out = []
    for row in conn.execute(
            "SELECT ci.case_id FROM case_identities ci JOIN cases c ON c.id = ci.case_id "
            "WHERE ci.logical_case_id = %s AND ci.role = 'linked' AND c.status <> ALL(%s) ORDER BY c.received_at",
            (case_id, list(CLOSED))).fetchall():
        link = _latest_link(conn, row["case_id"])
        if link and link["kind"] in BLOCKING_LINKS and link["decision_id"] is None:
            msg = {"possible_amendment": "A later delivery for this PO has different content: decide the amendment "
                                         "before approving.",
                   "po_collision": "A later delivery writes this PO differently: confirm whether it is the same PO.",
                   "external_amendment": "A later delivery changes a submitted order."}[link["kind"]]
            out.append(_blocker(BLOCKING_LINKS[link["kind"]], f"identity.{link['kind']}", str(row["case_id"]), msg,
                                link))
    return out


def summary(conn: psycopg.Connection, case_id: str) -> dict | None:
    """The identity part of a case view: who owns the PO, the latest link and the blockers."""
    ident = _identity(conn, case_id)
    if ident is None:
        return None
    link = _latest_link(conn, case_id)
    return {"role": ident["role"], "customer_id": ident["customer_id"], "po_original": ident["po_original"],
            "po_normalized": ident["po_normalized"], "po_norm_version": ident["po_norm_version"],
            "logical_case_id": str(ident["logical_case_id"]) if ident["logical_case_id"] else None,
            "link": None if link is None else {"id": link["id"], "kind": link["kind"],
                                               "revisions": {"this": link["case_revision_id"],
                                                             "logical": link["logical_revision_id"]},
                                               "detail": link["detail"], "decision": link["decision"]},
            "decision": decision_of(conn, case_id),
            "decided_secondaries": decided_secondaries(conn, case_id),
            "blockers": blockers(conn, case_id)}


def _decision_view(row: dict) -> dict:
    return {"id": row["id"], "decision": row["decision"], "link_id": row["link_id"],
            "case_id": str(row["case_id"]), "logical_case_id": str(row["logical_case_id"]),
            "revisions": {"this": row["this_number"], "logical": row["logical_number"]},
            "actor": row["actor"], "reason": row["reason"], "evidence": row["evidence"],
            "at": row["created_at"].isoformat(),
            "applied_as": row["applied_number"]}


_DECISIONS = (
    "SELECT d.*, rs.number AS this_number, rl.number AS logical_number, ra.number AS applied_number "
    "FROM case_link_decisions d JOIN revisions rs ON rs.id = d.case_revision_id "
    "JOIN revisions rl ON rl.id = d.logical_revision_id LEFT JOIN revisions ra ON ra.link_decision_id = d.id ")


def decision_by_id(conn: psycopg.Connection, decision_id: int) -> dict:
    return _decision_view(conn.execute(_DECISIONS + "WHERE d.id = %s", (decision_id,)).fetchone())


def decision_of(conn: psycopg.Connection, case_id: str) -> dict | None:
    """The latest reviewer decision made on this case's links (RC1-761), as the case view shows it."""
    row = conn.execute(_DECISIONS + "WHERE d.case_id = %s ORDER BY d.id DESC LIMIT 1", (case_id,)).fetchone()
    return None if row is None else _decision_view(row)


def decided_secondaries(conn: psycopg.Connection, case_id: str) -> list[dict]:
    """Decisions made on later deliveries of this logical case: amendments applied (with the revision they became),
    dismissed or referred, collisions ruled, repeats closed."""
    return [_decision_view(r) for r in conn.execute(_DECISIONS + "WHERE d.logical_case_id = %s ORDER BY d.id",
                                                   (case_id,)).fetchall()]

