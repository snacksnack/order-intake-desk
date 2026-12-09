"""Destination adapter (PRD section 12.1): reference reads, create_order, lookup, and receipt verification.

The adapter classifies every response by what it proves about the remote order:

- CREATED      an order exists; its receipt must still be verified against the intent (verify_receipt)
- REJECTED     a business rejection that guarantees no order and no stock reservation (SU-04, SU-07)
- CONFLICT     the key or external reference is already bound elsewhere; nothing was created by this request
- THROTTLED    nothing was created; retry the same key after retry_after seconds
- INVALID      the request broke the contract; nothing was created; a bug, not a retry
- UNKNOWN      the outcome is unknown: timeout, connection loss, 5xx or a malformed success. Reconcile by
               external reference, then retry with the same key. Never mint a new key for it (SU-06).

It refuses a destination that does not declare the capabilities this design relies on.
"""

import hashlib
import json
from dataclasses import dataclass, field
from decimal import Decimal

import httpx

REQUIRED_CAPABILITIES = ("durable_idempotency", "authoritative_lookup", "atomic_acceptance",
                         "structured_no_create_rejection")


class CapabilityError(RuntimeError):
    pass


@dataclass
class CreateOutcome:
    kind: str                     # CREATED | REJECTED | CONFLICT | THROTTLED | INVALID | UNKNOWN
    status: int | None
    body: dict | None
    replayed: bool = False
    retry_after: float | None = None
    detail: str | None = None


@dataclass
class LookupOutcome:
    found: bool
    receipt: dict | None = None
    # A miss is not proof the order does not exist: lookup may lag a commit (SU-06).
    detail: str | None = None


@dataclass
class ReceiptCheck:
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def payload_sha256(payload: dict) -> str:
    data = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return hashlib.sha256(data).hexdigest()


class ErpAdapter:
    def __init__(self, base_url: str, token: str, *, timeout: float = 10.0, client: httpx.Client | None = None):
        self.http = client or httpx.Client(base_url=base_url, timeout=timeout)
        self.http.headers["Authorization"] = f"Bearer {token}"

    def close(self) -> None:
        self.http.close()

    # --- capabilities and reference reads -------------------------------------------------------------------------
    def capabilities(self) -> dict:
        r = self.http.get("/v1/capabilities")
        r.raise_for_status()
        return r.json()

    def require_capabilities(self) -> dict:
        caps = self.capabilities()
        missing = [c for c in REQUIRED_CAPABILITIES if caps.get(c) is not True]
        if missing:
            raise CapabilityError("destination lacks required guarantees: " + ", ".join(missing)
                                  + ". A weaker connector needs its own design review before activation.")
        return caps

    def _get(self, path: str, **params) -> dict | None:
        r = self.http.get(path, params=params or None)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    def customer(self, customer_id: str) -> dict | None:
        return self._get(f"/v1/customers/{customer_id}")

    def product(self, sku: str) -> dict | None:
        return self._get(f"/v1/products/{sku}")

    def prices(self, customer_id: str) -> dict | None:
        return self._get(f"/v1/prices/{customer_id}")

    def inventory(self, sku: str | None = None) -> dict | None:
        return self._get("/v1/inventory", **({"sku": sku} if sku else {}))

    # --- orders ---------------------------------------------------------------------------------------------------
    def create_order(self, payload: dict, key: str) -> CreateOutcome:
        try:
            r = self.http.post("/v1/orders", json=payload, headers={"Idempotency-Key": key})
        except httpx.TimeoutException as exc:
            return CreateOutcome("UNKNOWN", None, None, detail=f"timeout: {type(exc).__name__}")
        except httpx.TransportError as exc:
            return CreateOutcome("UNKNOWN", None, None, detail=f"transport: {type(exc).__name__}")
        try:
            body = r.json()
        except ValueError:
            return CreateOutcome("UNKNOWN", r.status_code, None, detail="response is not JSON")
        error = body.get("error", {}) if isinstance(body, dict) else {}
        replayed = bool(body.get("replayed")) if isinstance(body, dict) else False
        if r.status_code in (200, 201):
            if body.get("rejected") and body.get("no_order_created"):
                return CreateOutcome("REJECTED", r.status_code, body, replayed=replayed)
            if body.get("order_id"):
                return CreateOutcome("CREATED", r.status_code, body, replayed=replayed)
            return CreateOutcome("UNKNOWN", r.status_code, body, detail="success without an order id")
        if r.status_code == 422 and body.get("rejected") and body.get("no_order_created") \
                and body.get("no_stock_reserved"):
            return CreateOutcome("REJECTED", r.status_code, body, replayed=replayed)
        if r.status_code == 409 and error.get("no_order_created"):
            return CreateOutcome("CONFLICT", r.status_code, body, detail=error.get("code"))
        if r.status_code == 429 and error.get("no_order_created"):
            retry = r.headers.get("Retry-After")
            return CreateOutcome("THROTTLED", 429, body, retry_after=float(retry) if retry else None)
        if r.status_code == 400 and error.get("no_order_created"):
            return CreateOutcome("INVALID", 400, body, detail=error.get("code"))
        return CreateOutcome("UNKNOWN", r.status_code, body, detail=error.get("code") or f"HTTP {r.status_code}")

    def lookup_by_external_reference(self, dataset: str, external_ref: str) -> LookupOutcome:
        r = self.http.get("/v1/orders", params={"dataset": dataset, "external_ref": external_ref})
        if r.status_code == 404:
            return LookupOutcome(False, detail="not visible (not proof of absence)")
        r.raise_for_status()
        return LookupOutcome(True, r.json())


def verify_receipt(payload: dict, receipt: dict) -> ReceiptCheck:
    """SU-05: a receipt counts only if it proves the destination holds exactly the approved order."""
    check = ReceiptCheck()
    p = check.problems
    for name in ("order_id", "external_ref", "payload_sha256", "committed_at", "lines", "subtotal", "currency"):
        if not receipt.get(name):
            p.append(f"receipt missing {name}")
    if p:
        return check
    expected_sha = payload_sha256(payload)
    if receipt["payload_sha256"] != expected_sha:
        p.append("payload hash differs from the approved payload")
    if isinstance(receipt.get("accepted"), dict) and payload_sha256(receipt["accepted"]) != expected_sha:
        p.append("accepted payload differs from the approved payload")
    for name in ("external_ref", "customer_id", "currency"):
        if receipt.get(name) != payload.get(name):
            p.append(f"{name}: receipt {receipt.get(name)!r} != approved {payload.get(name)!r}")
    if Decimal(receipt["subtotal"]) != Decimal(payload["subtotal"]):
        p.append(f"subtotal: receipt {receipt['subtotal']} != approved {payload['subtotal']}")
    mapped: dict[str, dict] = {}
    for line in receipt["lines"]:
        if line.get("line_ref") in mapped:
            p.append(f"line {line.get('line_ref')} mapped twice")
        mapped[line.get("line_ref")] = line
    for line in payload["lines"]:
        got = mapped.pop(line["line_ref"], None)
        if got is None:
            p.append(f"line {line['line_ref']} missing from receipt")
            continue
        for name in ("sku", "unit", "base_quantity"):
            if got.get(name) != line[name]:
                p.append(f"line {line['line_ref']} {name}: receipt {got.get(name)!r} != approved {line[name]!r}")
        for name in ("quantity", "unit_price", "amount"):
            if got.get(name) is None or Decimal(str(got[name])) != Decimal(line[name]):
                p.append(f"line {line['line_ref']} {name}: receipt {got.get(name)!r} != approved {line[name]!r}")
    p.extend(f"receipt has unexpected line {ref}" for ref in mapped)
    return check
