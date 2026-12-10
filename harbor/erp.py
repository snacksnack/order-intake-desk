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
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime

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


def canonical_bytes(payload: dict) -> bytes:
    """The contract's canonical JSON: sorted keys, no whitespace, UTF-8. The bytes the order desk hashes and sends."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def payload_sha256(payload: dict) -> str:
    return hashlib.sha256(canonical_bytes(payload)).hexdigest()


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
        """Send `payload` as its canonical bytes under `key`."""
        return self.send_order(canonical_bytes(payload), key)

    def send_order(self, body: bytes, key: str) -> CreateOutcome:
        """POST these exact bytes under `key` and classify the answer by what it proves. Never raises for a response
        the destination sends: anything that does not match the contract is UNKNOWN, with the reason in `detail`."""
        try:
            r = self.http.post("/v1/orders", content=body,
                               headers={"Idempotency-Key": key, "Content-Type": "application/json"})
        except httpx.TimeoutException as exc:
            return CreateOutcome("UNKNOWN", None, None, detail=f"timeout: {type(exc).__name__}")
        except httpx.TransportError as exc:
            return CreateOutcome("UNKNOWN", None, None, detail=f"transport: {type(exc).__name__}")
        return classify(r.status_code, r.content, r.headers.get("Retry-After"))

    def lookup_by_external_reference(self, dataset: str, external_ref: str) -> LookupOutcome:
        r = self.http.get("/v1/orders", params={"dataset": dataset, "external_ref": external_ref})
        if r.status_code == 404:
            return LookupOutcome(False, detail="not visible (not proof of absence)")
        r.raise_for_status()
        return LookupOutcome(True, r.json())


def _no_create(obj: dict) -> bool:
    """All three explicit guarantees, as JSON true (not merely truthy)."""
    return all(obj.get(k) is True for k in ("rejected", "no_order_created", "no_stock_reserved"))


def _retry_after(raw: str | None) -> tuple[float | None, str | None]:
    """Retry-After as seconds (delta-seconds or an HTTP date). An unusable value is reported, not trusted."""
    if raw is None:
        return None, "no Retry-After"
    text = raw.strip()
    try:
        seconds = float(text)
    except ValueError:
        try:
            when = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            return None, f"invalid Retry-After {raw[:40]!r}"
        if when.tzinfo is None:
            return None, f"invalid Retry-After {raw[:40]!r}"
        seconds = (when - datetime.now(UTC)).total_seconds()
        return max(seconds, 0.0), None
    if not math.isfinite(seconds) or seconds < 0:
        return None, f"invalid Retry-After {raw[:40]!r}"
    return seconds, None


def classify(status: int, content: bytes, retry_after: str | None = None) -> CreateOutcome:
    """Classify a create response by what it proves (contract v1.2). Pure, so every shape can be tested directly."""
    try:
        body = json.loads(content)
    except (ValueError, UnicodeDecodeError):
        return CreateOutcome("UNKNOWN", status, None, detail="response is not JSON")
    if not isinstance(body, dict):
        return CreateOutcome("UNKNOWN", status, None, detail=f"response is JSON {type(body).__name__}, not an object")
    error = body.get("error") if isinstance(body.get("error"), dict) else {}
    replayed = body.get("replayed") is True
    if status in (200, 201):
        if body.get("rejected") is not None or body.get("no_order_created") is not None:
            if _no_create(body):
                return CreateOutcome("REJECTED", status, body, replayed=replayed)
            return CreateOutcome("UNKNOWN", status, body, replayed=replayed,
                                 detail="rejection without all three no-create guarantees")
        if isinstance(body.get("order_id"), str) and body["order_id"]:
            return CreateOutcome("CREATED", status, body, replayed=replayed)
        return CreateOutcome("UNKNOWN", status, body, detail="success without an order id")
    if status == 422:
        if _no_create(body):
            return CreateOutcome("REJECTED", status, body, replayed=replayed)
        return CreateOutcome("UNKNOWN", status, body, detail="422 without all three no-create guarantees")
    code = error.get("code") if isinstance(error.get("code"), str) else None
    if status in (400, 409, 429) and error.get("no_order_created") is not True:
        return CreateOutcome("UNKNOWN", status, body, detail=f"HTTP {status} without a no-create guarantee")
    if status == 409:
        return CreateOutcome("CONFLICT", status, body, detail=code)
    if status == 429:
        seconds, problem = _retry_after(retry_after)
        return CreateOutcome("THROTTLED", status, body, retry_after=seconds, detail=problem)
    if status == 400:
        return CreateOutcome("INVALID", status, body, detail=code)
    return CreateOutcome("UNKNOWN", status, body, detail=code or f"HTTP {status}")


def _decimal(value) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def verify_receipt(command: dict, receipt, *, expected_sha256: str | None = None,
                   expected_dataset: str | None = None) -> ReceiptCheck:
    """SU-05: a receipt counts only if it proves the destination holds exactly the approved order.

    It is compared with the stored command and the stored command hash (`expected_sha256`; recomputed from `command`
    only when none is given) and the intent's dataset. Every field is checked whatever the claimed hash says, and a
    malformed receipt yields problems, never an exception. An empty problem list is the only success."""
    check = ReceiptCheck()
    p = check.problems
    want_sha = expected_sha256 or payload_sha256(command)
    want_dataset = expected_dataset or command.get("dataset")
    if payload_sha256(command) != want_sha:
        p.append("the stored command does not hash to the stored command hash")
    if not isinstance(receipt, dict):
        p.append(f"receipt is {type(receipt).__name__}, not an object")
        return check
    for name in ("order_id", "dataset", "external_ref", "customer_id", "payload_sha256", "committed_at", "currency",
                 "subtotal"):
        if not isinstance(receipt.get(name), str) or not receipt[name]:
            p.append(f"receipt missing {name}")
    if isinstance(receipt.get("committed_at"), str) and receipt["committed_at"]:
        try:
            datetime.fromisoformat(receipt["committed_at"])
        except ValueError:
            p.append(f"committed_at {receipt['committed_at'][:40]!r} is not a timestamp")
    if receipt.get("payload_sha256") is not None and receipt.get("payload_sha256") != want_sha:
        p.append("payload hash differs from the approved command hash")
    accepted = receipt.get("accepted")
    if not isinstance(accepted, dict):
        p.append("receipt missing the accepted payload")
    else:
        if payload_sha256(accepted) != want_sha:
            p.append("accepted payload does not hash to the approved command hash")
        if accepted != command:
            p.append("accepted payload differs from the approved command")
    if receipt.get("dataset") is not None and receipt.get("dataset") != want_dataset:
        p.append(f"dataset: receipt {receipt.get('dataset')!r} != approved {want_dataset!r}")
    for name in ("external_ref", "customer_id", "currency"):
        if receipt.get(name) is not None and receipt.get(name) != command.get(name):
            p.append(f"{name}: receipt {receipt.get(name)!r} != approved {command.get(name)!r}")
    if receipt.get("subtotal") is not None:
        got = _decimal(receipt.get("subtotal"))
        if got is None or got != _decimal(command.get("subtotal")):
            p.append(f"subtotal: receipt {receipt.get('subtotal')!r} != approved {command.get('subtotal')!r}")

    lines = receipt.get("lines")
    if not isinstance(lines, list) or not lines:
        p.append("receipt missing lines")
        lines = []
    mapped: dict[str, dict] = {}
    for n, line in enumerate(lines, 1):
        if not isinstance(line, dict) or not isinstance(line.get("line_ref"), str):
            p.append(f"receipt line {n} is malformed")
            continue
        if line["line_ref"] in mapped:
            p.append(f"line {line['line_ref']} mapped twice")
        mapped[line["line_ref"]] = line
    for line in command.get("lines") or []:
        ref = line["line_ref"]
        got = mapped.pop(ref, None)
        if got is None:
            p.append(f"line {ref} missing from receipt")
            continue
        for name in ("sku", "unit", "base_quantity", "price_unit"):
            if got.get(name) != line[name] or isinstance(got.get(name), bool):
                p.append(f"line {ref} {name}: receipt {got.get(name)!r} != approved {line[name]!r}")
        for name in ("quantity", "unit_price", "amount"):
            value = _decimal(got.get(name))
            if value is None or value != _decimal(line[name]):
                p.append(f"line {ref} {name}: receipt {got.get(name)!r} != approved {line[name]!r}")
    p.extend(f"receipt has unexpected line {ref}" for ref in mapped)
    return check
