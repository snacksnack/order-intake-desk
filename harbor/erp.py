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
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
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
    detail: str | None = None     # a stable description: never contains values the destination sent
    raw: str | None = None        # the response text, kept when `body` is not a faithful copy of it (or is None)
    retry_problem: str | None = None   # THROTTLED only: ABSENT | UNUSABLE | TOO_LONG when retry_after is None
    # TOO_LONG only: the time the destination asked us to wait until, when a datetime can represent it. None with
    # TOO_LONG means the wait is real but unrepresentable (e.g. infinity): an unresolved wait, never a short one.
    retry_until: datetime | None = None


@dataclass
class LookupOutcome:
    """A lookup by external reference, classified by what it proves (RC1-749):

    - FOUND        an order is visible; its receipt still has to verify against the intent (verify_receipt)
    - NOT_VISIBLE  the contract's 404 NOT_FOUND. Never proof of absence: lookup may lag a commit (SU-06)
    - UNKNOWN      anything else (timeout, transport, 5xx, malformed). Proves nothing.
    """
    kind: str
    status: int | None
    body: dict | None = None
    detail: str | None = None     # stable, value-free
    raw: str | None = None

    @property
    def found(self) -> bool:
        return self.kind == "FOUND"

    @property
    def receipt(self) -> dict | None:
        return self.body if self.kind == "FOUND" else None


@dataclass
class ReceiptCheck:
    """`problems` are full messages with the received values: evidence for the protected outcome record. `codes` are
    stable, value-free codes (one per problem) safe for logs and case events."""
    problems: list[str] = field(default_factory=list)
    codes: list[str] = field(default_factory=list)

    def add(self, code: str, message: str) -> None:
        self.codes.append(code)
        self.problems.append(message)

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
        """Never raises for anything the destination (or the network) does: see LookupOutcome."""
        try:
            r = self.http.get("/v1/orders", params={"dataset": dataset, "external_ref": external_ref})
        except httpx.TimeoutException as exc:
            return LookupOutcome("UNKNOWN", None, detail=f"timeout: {type(exc).__name__}")
        except httpx.TransportError as exc:
            return LookupOutcome("UNKNOWN", None, detail=f"transport: {type(exc).__name__}")
        return classify_lookup(r.status_code, r.content)


MAX_RETRY_AFTER_SECONDS = 86_400.0   # a longer wait is not a schedule; it is recorded and left for a person
MAX_RAW_CHARS = 65_536
# The codes contract v1.2 defines (docs/sandbox-erp-contract.md). Only these are repeated outside the protected
# outcome record; any other value, however code-shaped, becomes UNRECOGNIZED (tests/test_submit_contract.py checks
# this list against every code the sandbox can send).
ERROR_CODES = frozenset({
    "IDEMPOTENCY_CONFLICT", "EXTERNAL_REFERENCE_EXISTS", "DATASET_RETIRED", "THROTTLED", "UNAVAILABLE",
    "INVALID_REQUEST", "IDEMPOTENCY_KEY_REQUIRED", "RESPONSE_DROPPED", "NOT_FOUND", "UNAUTHENTICATED", "ERROR"})
REJECTION_CODES = frozenset({
    "UNKNOWN_CUSTOMER", "UNKNOWN_SHIP_TO", "UNKNOWN_SKU", "DISCONTINUED_SKU", "UNIT_NOT_SOLD", "FRACTIONAL_PACK",
    "BASE_QUANTITY_MISMATCH", "PRICE_UNIT_MISMATCH", "PRICE_CHANGED", "AMOUNT_MISMATCH", "SUBTOTAL_MISMATCH",
    "INSUFFICIENT_STOCK", "CURRENCY_UNSUPPORTED", "INJECTED_REJECTION"})
UNRECOGNIZED = "UNRECOGNIZED"
_ORDER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,99}$")
_NOT_A_NUMBER = "<non-finite number>"


def error_code(value) -> str:
    """A destination error code, if the contract defines it; otherwise UNRECOGNIZED. Never the value itself."""
    return value if isinstance(value, str) and value in ERROR_CODES else UNRECOGNIZED


def rejection_code(value) -> str:
    """A destination rejection reason code, if the contract defines it; otherwise UNRECOGNIZED."""
    return value if isinstance(value, str) and value in REJECTION_CODES else UNRECOGNIZED


def _raw(content: bytes) -> str:
    """The response as storable text: bounded, invalid UTF-8 replaced, NUL replaced (Postgres text has no NUL)."""
    return content[:MAX_RAW_CHARS * 4].decode("utf-8", errors="replace").replace("\x00", "\ufffd")[:MAX_RAW_CHARS]


_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


def _scrub(obj):
    """Characters Postgres text and jsonb refuse, NUL and unpaired surrogates (JSON escapes like \\ud800 that Python
    keeps as lone code points), become U+FFFD, in keys and values. Returns (object, changed)."""
    if isinstance(obj, str):
        return (_UNSTORABLE.sub("\ufffd", obj), True) if _UNSTORABLE.search(obj) else (obj, False)
    if isinstance(obj, list):
        pairs = [_scrub(v) for v in obj]
        return [v for v, _ in pairs], any(c for _, c in pairs)
    if isinstance(obj, dict):
        out, changed = {}, False
        for k, v in obj.items():
            (k2, ck), (v2, cv) = _scrub(k), _scrub(v)
            out[k2], changed = v2, changed or ck or cv
        return out, changed
    return obj, False


def parse_response(content: bytes):
    """JSON that can be stored and hashed: a non-finite number (1e400, NaN, Infinity) becomes a marker string and NUL
    characters are replaced. Returns (object, lossy). Raises ValueError for anything that is not JSON."""
    lossy = False

    def not_a_number(_text):
        nonlocal lossy
        lossy = True
        return _NOT_A_NUMBER

    def number(text):
        value = float(text)
        return value if math.isfinite(value) else not_a_number(text)

    try:
        obj = json.loads(content, parse_float=number, parse_constant=not_a_number)
        obj, changed = _scrub(obj)
    except (UnicodeDecodeError, RecursionError) as exc:
        raise ValueError(type(exc).__name__) from None
    return obj, lossy or changed


def _no_create(obj: dict) -> bool:
    """All three explicit guarantees, as JSON true (not merely truthy)."""
    return all(obj.get(k) is True for k in ("rejected", "no_order_created", "no_stock_reserved"))


_RETRY_PROBLEMS = {"ABSENT": "Retry-After absent", "UNUSABLE": "Retry-After unusable",
                   "TOO_LONG": f"Retry-After above {MAX_RETRY_AFTER_SECONDS:.0f} s"}


def _retry_after(raw: str | None) -> tuple[float | None, str | None, datetime | None]:
    """Retry-After as (seconds, problem, until).

    Seconds (delta-seconds or an HTTP date) when at most MAX_RETRY_AFTER_SECONDS; otherwise None and a typed problem:
    ABSENT, UNUSABLE, or TOO_LONG. For TOO_LONG, `until` is the destination's actual deadline when a datetime can
    represent it (never shortened), else None: an unresolved wait. An unusable value is reported, not trusted."""
    if raw is None:
        return None, "ABSENT", None
    text = raw.strip()
    now = datetime.now(UTC)
    when = None
    try:
        seconds = float(text)
    except ValueError:
        try:
            when = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError, OverflowError):
            return None, "UNUSABLE", None
        if when.tzinfo is None:
            return None, "UNUSABLE", None
        seconds = max((when - now).total_seconds(), 0.0)
    if math.isnan(seconds) or seconds < 0:
        return None, "UNUSABLE", None
    if seconds > MAX_RETRY_AFTER_SECONDS:   # infinity included: the destination asked for longer than we wait
        if when is None:
            try:
                when = now + timedelta(seconds=seconds)
            except (OverflowError, ValueError):
                when = None                   # real, but beyond any datetime: unresolved
        return None, "TOO_LONG", when
    return seconds, None, None


def classify(status: int, content: bytes, retry_after: str | None = None) -> CreateOutcome:
    """Classify a create response by what it proves (contract v1.2). Pure, so every shape can be tested directly.
    `detail` never repeats a value the destination sent; `raw` keeps the response text whenever `body` is absent or
    not a faithful copy, for the protected outcome record."""
    try:
        body, lossy = parse_response(content)
    except ValueError:
        return CreateOutcome("UNKNOWN", status, None, detail="response is not JSON", raw=_raw(content))
    if not isinstance(body, dict):
        return CreateOutcome("UNKNOWN", status, None, detail=f"response is JSON {type(body).__name__}, not an object",
                             raw=_raw(content))
    out = _classify(status, body, retry_after)
    if lossy:
        out.raw = _raw(content)
        note = "response had non-finite numbers or unstorable characters (raw kept)"
        out.detail = f"{out.detail}; {note}" if out.detail else note
    return out


def _classify(status: int, body: dict, retry_after: str | None) -> CreateOutcome:
    error = body.get("error") if isinstance(body.get("error"), dict) else {}
    replayed = body.get("replayed") is True
    if status in (200, 201):
        if body.get("rejected") is not None or body.get("no_order_created") is not None:
            if _no_create(body):
                return CreateOutcome("REJECTED", status, body, replayed=replayed)
            return CreateOutcome("UNKNOWN", status, body, replayed=replayed,
                                 detail="rejection without all three no-create guarantees")
        order_id = body.get("order_id")
        if isinstance(order_id, str) and _ORDER_ID.match(order_id):
            return CreateOutcome("CREATED", status, body, replayed=replayed)
        if order_id not in (None, ""):
            return CreateOutcome("UNKNOWN", status, body, detail="success with a malformed order id")
        return CreateOutcome("UNKNOWN", status, body, detail="success without an order id")
    if status == 422:
        if _no_create(body):
            return CreateOutcome("REJECTED", status, body, replayed=replayed)
        return CreateOutcome("UNKNOWN", status, body, detail="422 without all three no-create guarantees")
    code = error_code(error.get("code"))
    if status in (400, 409, 429) and error.get("no_order_created") is not True:
        return CreateOutcome("UNKNOWN", status, body, detail=f"HTTP {status} without a no-create guarantee")
    if status == 409:
        return CreateOutcome("CONFLICT", status, body, detail=code)
    if status == 429:
        seconds, problem, until = _retry_after(retry_after)
        return CreateOutcome("THROTTLED", status, body, retry_after=seconds,
                             detail=_RETRY_PROBLEMS.get(problem), retry_problem=problem, retry_until=until)
    if status == 400:
        return CreateOutcome("INVALID", status, body, detail=code)
    return CreateOutcome("UNKNOWN", status, body,
                         detail=f"HTTP {status}" if code == UNRECOGNIZED else f"HTTP {status} {code}")


def classify_lookup(status: int, content: bytes) -> LookupOutcome:
    """Classify a lookup response (contract v1.2) as hardened as `classify`: never raises, never repeats a value."""
    try:
        body, lossy = parse_response(content)
    except ValueError:
        return LookupOutcome("UNKNOWN", status, None, detail="response is not JSON", raw=_raw(content))
    raw = _raw(content) if lossy else None
    if not isinstance(body, dict):
        return LookupOutcome("UNKNOWN", status, None, detail=f"response is JSON {type(body).__name__}, not an object",
                             raw=_raw(content))
    if status == 404:
        error = body.get("error") if isinstance(body.get("error"), dict) else {}
        if error.get("code") == "NOT_FOUND":
            return LookupOutcome("NOT_VISIBLE", status, body, detail="not visible (not proof of absence)", raw=raw)
        return LookupOutcome("UNKNOWN", status, body, detail="404 without the contract's NOT_FOUND", raw=raw)
    if status == 200:
        order_id = body.get("order_id")
        if isinstance(order_id, str) and _ORDER_ID.match(order_id):
            return LookupOutcome("FOUND", status, body, raw=raw)
        return LookupOutcome("UNKNOWN", status, body, detail="lookup without a well-formed order id", raw=raw)
    return LookupOutcome("UNKNOWN", status, body, detail=f"HTTP {status}", raw=raw)


def _decimal(value) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def _hash_or_none(obj) -> str | None:
    try:
        return payload_sha256(obj)
    except (ValueError, TypeError, RecursionError):
        return None


def verify_receipt(command: dict, receipt, *, expected_sha256: str | None = None,
                   expected_dataset: str | None = None) -> ReceiptCheck:
    """SU-05: a receipt counts only if it proves the destination holds exactly the approved order.

    It is compared with the stored command and the stored command hash (`expected_sha256`; recomputed from `command`
    only when none is given) and the intent's dataset. Every field is checked whatever the claimed hash says, and a
    malformed receipt yields problems, never an exception. An empty problem list is the only success. Each problem has
    a value-free code (`codes`) built only from field names and the approved line references."""
    check = ReceiptCheck()
    add = check.add
    want_sha = expected_sha256 or payload_sha256(command)
    want_dataset = expected_dataset or command.get("dataset")
    if payload_sha256(command) != want_sha:
        add("COMMAND_HASH_MISMATCH", "the stored command does not hash to the stored command hash")
    if not isinstance(receipt, dict):
        add("RECEIPT_NOT_OBJECT", f"receipt is {type(receipt).__name__}, not an object")
        return check
    for name in ("order_id", "dataset", "external_ref", "customer_id", "payload_sha256", "committed_at", "currency",
                 "subtotal"):
        if not isinstance(receipt.get(name), str) or not receipt[name]:
            add(f"MISSING:{name}", f"receipt missing {name}")
    if isinstance(receipt.get("committed_at"), str) and receipt["committed_at"]:
        try:
            datetime.fromisoformat(receipt["committed_at"])
        except ValueError:
            add("MALFORMED:committed_at", f"committed_at {receipt['committed_at'][:40]!r} is not a timestamp")
    if receipt.get("payload_sha256") is not None and receipt.get("payload_sha256") != want_sha:
        add("MISMATCH:payload_sha256", "payload hash differs from the approved command hash")
    accepted = receipt.get("accepted")
    if not isinstance(accepted, dict):
        add("MISSING:accepted", "receipt missing the accepted payload")
    else:
        if _hash_or_none(accepted) != want_sha:
            add("MISMATCH:accepted_sha256", "accepted payload does not hash to the approved command hash")
        if accepted != command:
            add("MISMATCH:accepted", "accepted payload differs from the approved command")
    if receipt.get("dataset") is not None and receipt.get("dataset") != want_dataset:
        add("MISMATCH:dataset", f"dataset: receipt {receipt.get('dataset')!r} != approved {want_dataset!r}")
    for name in ("external_ref", "customer_id", "currency"):
        if receipt.get(name) is not None and receipt.get(name) != command.get(name):
            add(f"MISMATCH:{name}", f"{name}: receipt {receipt.get(name)!r} != approved {command.get(name)!r}")
    if receipt.get("subtotal") is not None:
        got = _decimal(receipt.get("subtotal"))
        if got is None or got != _decimal(command.get("subtotal")):
            add("MISMATCH:subtotal",
                f"subtotal: receipt {receipt.get('subtotal')!r} != approved {command.get('subtotal')!r}")

    lines = receipt.get("lines")
    if not isinstance(lines, list) or not lines:
        add("MISSING:lines", "receipt missing lines")
        lines = []
    approved_refs = {line["line_ref"] for line in command.get("lines") or []}
    mapped: dict[str, dict] = {}
    for n, line in enumerate(lines, 1):
        if not isinstance(line, dict) or not isinstance(line.get("line_ref"), str):
            add("LINE_MALFORMED", f"receipt line {n} is malformed")
            continue
        ref = line["line_ref"]
        if ref in mapped:
            add(f"LINE_DUPLICATE:{ref}" if ref in approved_refs else "LINE_DUPLICATE", f"line {ref!r} mapped twice")
        mapped[ref] = line
    for line in command.get("lines") or []:
        ref = line["line_ref"]
        got = mapped.pop(ref, None)
        if got is None:
            add(f"LINE_MISSING:{ref}", f"line {ref} missing from receipt")
            continue
        for name in ("sku", "unit", "base_quantity", "price_unit"):
            if got.get(name) != line[name] or isinstance(got.get(name), bool):
                add(f"LINE_MISMATCH:{ref}.{name}",
                    f"line {ref} {name}: receipt {got.get(name)!r} != approved {line[name]!r}")
        for name in ("quantity", "unit_price", "amount"):
            value = _decimal(got.get(name))
            if value is None or value != _decimal(line[name]):
                add(f"LINE_MISMATCH:{ref}.{name}",
                    f"line {ref} {name}: receipt {got.get(name)!r} != approved {line[name]!r}")
    for ref in mapped:
        add("LINE_UNEXPECTED", f"receipt has unexpected line {ref!r}")
    return check
