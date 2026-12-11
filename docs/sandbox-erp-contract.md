# Sandbox ERP adapter contract (v1.3)

The destination the order desk submits to (PRD section 12, RC1-748, ADRs 0005 and 0012). Synthetic: every order
lands in a test dataset of Harbor Office Supply. Code: `sandbox_erp/` (service), `harbor/erp.py` (adapter).
Tests: `tests/integration/test_sandbox_erp.py`.

## Capabilities

`GET /v1/capabilities` declares what the destination guarantees. The adapter refuses a destination missing any of
the first four; a weaker connector needs its own design review before activation (12.1). Since v1.3 it also states
`sandbox_id`: a uuid its database creates once (`sandbox_identity`, immutable by trigger; a restore keeps it). Harbor
checks it before it sends the reset credential (ADR 0031).

| Capability | Meaning |
|---|---|
| `durable_idempotency` | A key's result (order or rejection) is stored in the same transaction as the order |
| `authoritative_lookup` | Lookup by external reference or by key returns the stored receipt |
| `atomic_acceptance` | Terms, stock, reservation, order and receipt commit together or not at all |
| `structured_no_create_rejection` | A business rejection states that no order and no reservation exist |
| `lookup_consistency` | `read_your_writes`; the delay-lookup fault simulates a lagging lookup |
| `compared_fields` | The fields checked against current facts (below) |

## Endpoints

Order API: `Authorization: Bearer <service token>`. Admin API: a separate admin token.

| Method and path | Purpose |
|---|---|
| `GET /v1/customers/{id}`, `/v1/products/{sku}`, `/v1/prices/{customer_id}`, `/v1/inventory?sku=` | Reference reads, with dataset and versions; prices and inventory also carry `as_of` |
| `POST /v1/orders` + `Idempotency-Key` | Create an order |
| `GET /v1/orders?dataset=&external_ref=` | Lookup by external reference |
| `GET /v1/idempotency/{key}?dataset=` | The stored result for a key (a sandbox convenience; Harbor does not call it) |
| `POST /admin/reset` | Retire the dataset and seed a new one. Refused `409 OWNED_USE_CAS` once an owner is configured |
| `POST /admin/datasets` | The owner's compare-and-set reset (v1.3): reset-only token, see below |
| `POST /admin/faults`, `GET /admin/fault-events` | Fault injection and its ground truth (only if enabled) |
| `POST /admin/facts` | Change a price or a stock level now (only if faults are enabled; logged as a fault event) |

## Dataset reset by its owner (v1.3, RC1-774, ADR 0031)

`POST /admin/datasets {dataset, expect_current, owner}` with `Authorization: Bearer <reset token>`
(`SANDBOX_RESET_TOKEN`, accepted by this endpoint only). `owner` must equal `SANDBOX_RESET_OWNER`, which must be set,
otherwise `403 NOT_OWNER`. One transaction, serialized with every other reset by one advisory lock, then holding the
current dataset row `FOR UPDATE` (only a retired row is ever `RETIRED_FOREVER`; an identical repeat is
`ALREADY_CURRENT`):

| Sandbox state | Answer | Writes |
|---|---|---|
| current = `dataset` | `200 ALREADY_CURRENT` | nothing |
| `dataset` exists and is retired | `409 RETIRED_FOREVER` | nothing |
| current = `expect_current` | `201 SEEDED` | retire current, seed `dataset` |
| otherwise | `409 STALE_RESET {current}` | nothing |

Every answer is `{code, sandbox_id, current, ...}`. A trigger makes `retired_at` settable once and never cleared, and
refuses deleting a dataset, so a retired dataset is never current again. A create checks its dataset again inside its
own transaction, holding the row `FOR SHARE`: it commits before a retirement or is refused `409 DATASET_RETIRED` after
it. Lookups of a retired dataset keep answering. `python -m sandbox_erp.seed --dataset ID --expect-current ID` calls
the same function; `--reset` is refused once an owner is set.

## Versions (v1.1)

Every reference read states the current `dataset`, `catalog_version` and `price_version`. Any change to the catalog
(status, packaging, price unit) bumps `catalog_version`; a new price list bumps `price_version`. A single price or
stock change does not: it is a current fact, and Harbor's validation reports it as PRICE_MISMATCH or
INSUFFICIENT_STOCK, not as a different version (ADR 0016). Harbor reads prices and inventory for validation
(`harbor.erp_facts`) and compares `price_version` and `catalog_version` with the revision's reference.

## Payload (`order-1.0`, SU-02)

`schema_version`, `dataset`, `external_ref` (stable logical order reference), `customer_id`, `po_reference`
{original, normalized}, `ship_to` {address_id, lines, city, state, postal_code}, `requested_date` (key required,
may be null), `currency`, `lines` [{line_ref, sku, unit, quantity, base_quantity, price_unit, unit_price, amount}],
`subtotal`, `traceability` {case_id, revision, approval_id}.

Decimals are canonical strings: amounts `0.00`, unit prices two to four places with no trailing zero past the
cent, quantities without trailing zeros. The payload hash is SHA-256 over sorted-key compact JSON, so a retry is
byte-equivalent. A non-canonical or malformed payload is refused with 400 `INVALID_REQUEST` and nothing is created.

## Compared fields (SU-04)

Checked against current facts inside the create transaction: customer, ship-to address belongs to the customer,
currency (USD), and per line: SKU exists and is active, unit is a sold pack, `quantity x pack size =
base_quantity` (fractional packs only where allowed), price unit, unit price equals the customer's current price,
`amount = round_half_up(unit_price x base_quantity / price_unit_size)`; then subtotal equals the sum of line
amounts, and stock for each SKU's total across lines is available. Descriptions and other catalog fields are not
compared, so unrelated catalog changes do not reject an otherwise identical order.

## Results

| HTTP | Adapter class | Guarantee |
|---|---|---|
| 201 | CREATED | Order committed; receipt follows. Verify it before trusting it (SU-05) |
| 200 + `replayed` | CREATED or REJECTED | Same key and payload: the original result |
| 422 | REJECTED | `rejected`, `no_order_created` and `no_stock_reserved`, with `reasons` [{code, field, line_ref, expected, received}] |
| 409 `IDEMPOTENCY_CONFLICT` | CONFLICT | Same key, different payload. Nothing created |
| 409 `EXTERNAL_REFERENCE_EXISTS` | CONFLICT | Another key already created this external reference; returns its order id |
| 409 `DATASET_RETIRED` | CONFLICT | The request names a retired dataset. Nothing created |
| 429 + `Retry-After` | THROTTLED | Nothing created |
| 400 | INVALID | Contract violation. Nothing created |
| 5xx, timeout, connection loss, malformed success | UNKNOWN | Outcome unknown: look up by external reference, retry the same key (SU-06) |

Rejection codes: UNKNOWN_CUSTOMER, UNKNOWN_SHIP_TO, UNKNOWN_SKU, DISCONTINUED_SKU, UNIT_NOT_SOLD, FRACTIONAL_PACK,
BASE_QUANTITY_MISMATCH, PRICE_UNIT_MISMATCH, PRICE_CHANGED, AMOUNT_MISMATCH, SUBTOTAL_MISMATCH, INSUFFICIENT_STOCK,
CURRENCY_UNSUPPORTED, INJECTED_REJECTION.

A rejection counts only with all three guarantees present as JSON `true`, fresh or replayed; anything less is UNKNOWN
(v1.2). A 400, 409 or 429 without `error.no_order_created: true` is UNKNOWN too, and so is any body that is not a JSON
object. An unusable `Retry-After` (absent, negative, not a number or HTTP date, or longer than 86,400 s) leaves the
class THROTTLED with no wait time and the reason recorded (`harbor.erp.classify`). Non-finite numbers, NUL and
unpaired surrogates in a response are replaced before it is hashed or stored, and the raw text is kept with the
outcome. Harbor repeats a destination code outside the protected outcome record only if it is one of the codes
listed in this contract; any other code becomes `UNRECOGNIZED`. Adding a code means adding it to
`harbor.erp.ERROR_CODES` or `REJECTION_CODES` (a test fails otherwise).

A rejection is the key's final result: the same key replays it. A corrected order is sent under a new key with the
same external reference (SU-07).

## Receipt (SU-05)

`order_id`, `dataset`, `external_ref`, `customer_id`, `payload_sha256`, `accepted` (the business payload as
stored), `committed_at`, `currency`, `subtotal`, and `lines` [{line_no, line_ref, sku, unit, quantity,
base_quantity, price_unit, unit_price, amount}] (`price_unit` since v1.2). `harbor.erp.verify_receipt` requires every
field, `accepted` included, and compares the hash with the intent's stored command hash, `accepted` with the stored
command, the dataset with the intent's, and every line mapping including `price_unit`. A matching hash does not
excuse missing or contradictory content; any problem means the order is not confirmed.

## Requests (v1.2)

Harbor sends the canonical JSON bytes of the stored command (sorted keys, no whitespace, UTF-8), never a
re-serialization, under the stored `Idempotency-Key`. The sandbox records the SHA-256 of every create request's raw
body in `received_requests`. That table is simulator-only ground truth for tests: the order API never returns it,
and Harbor's reconciliation (RC1-749) must use only the public contract (receipts and lookups).

## Reconciliation (RC1-749, ADR 0021)

Harbor reconciles an uncertain create with `GET /v1/orders?dataset=&external_ref=` first, then the same key and the
same bytes. A lookup 200 is a receipt and is verified exactly like a create receipt. Only a 404 whose error code is
`NOT_FOUND` means "not visible", and it never proves absence (lookups may lag a commit); any other answer proves
nothing. The same-key retry replays the key's stored result, so it reconciles a commit the lookup cannot see yet.
Lookup by key adds nothing to that and is not part of Harbor's adapter interface (PRD 12.1).

## Fault injection (12.2)

Off unless `SANDBOX_FAULTS_ENABLED=1`, and admin-token only. Each fault is armed for the next request, or for one
external reference, and logged with its ground truth when it fires. The order API never exposes that log.

| Kind | Effect |
|---|---|
| `reject_before_create` | Structured no-create rejection (`INJECTED_REJECTION`) |
| `delay_before_commit` | Sleeps inside the transaction before commit |
| `drop_response_after_commit` | Commits, then holds the response past the client's timeout |
| `temporary_429` | 429 with `Retry-After`, nothing created |
| `transient_5xx` | 503 (or the given status), nothing created |
| `delay_lookup_visibility` | Lookup by external reference returns 404 for N seconds after commit |
| `mismatched_receipt` | Commits correctly, returns a receipt with a wrong subtotal, a dropped line, a changed quantity or hash |
| `change_stock` | Lowers on-hand stock just before the atomic check |
| `change_price` | Changes the customer's price just before the atomic check |
| `replay_concurrently` | Processes the request twice at once |

`change_stock` and `change_price` fire inside order creation, so they test the destination's own check. To change a
fact between two validations, use `POST /admin/facts` with `{customer_id, sku, unit_price}` or `{sku, on_hand}`. It
applies at once, records a `set_price` or `set_stock` event with the before and after values, and bumps no version.
