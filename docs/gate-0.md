# Gate 0: contract freeze

Status: **Proposed** (RC1-740, 2026-12-08). Frozen when Reid approves. After that, a change to anything here is a
versioned decision with a reason, recorded below, never a silent edit after results are known (PRD section 1).

Everything in this repository is synthetic: Harbor Office Supply, its customers, people, addresses, catalog,
prices and stock are fictional. Targets below are proposed release requirements, not measured results.

## 1. Supported profile

| Item | Choice | Where |
|---|---|---|
| Distributor / warehouse / currency | Harbor Office Supply, WH-01, USD | `reference/v1/profile.yaml` |
| Customers | 3: law firm (PDF), school district (.xlsx), dental group (.eml) | `reference/v1/customers.yaml` |
| Catalog | 110 active, 6 discontinued, explicit packaging per product | `reference/v1/catalog.yaml` |
| Prices | one authoritative price per customer and active SKU, per the product's price unit | `reference/v1/prices.yaml` |
| Inventory | one snapshot, base units on hand | `reference/v1/inventory.yaml` |
| Reference versions and hashes | pinned | `reference/v1/MANIFEST.json` |

## 2. Commercial and reference semantics

- Money is decimal end to end; binary floats are refused. Unit prices have at most 4 decimal places; amounts 2.
- A line amount is `unit_price x base_qty / price_unit_size`, computed exactly, then rounded half-up to the cent
  once. The subtotal is the sum of rounded lines. Extra precision is rejected, never truncated. AT-11 reproduces
  the PRD example: 2 cartons + 3 boxes = 20 reams + 36 pens = $108.00 + $28.80 = **$136.80**.
- A unit means only what the selected product's packaging says. "Box" is 12 for every pen; only PEN-2001 and
  PEN-2002 have a "case". Fractional packs are allowed only where the packaging row sets `allow_fractional`.
- Quantities normalize to whole base units, at most 100,000 per line.
- **PRICE_MISMATCH vs TOTAL_MISMATCH.** TOTAL_MISMATCH checks the document's own arithmetic: the stated subtotal
  against the sum of its quoted line amounts. A quoted price that differs from the customer's authoritative price is
  PRICE_MISMATCH only, so one stale quote raises one blocker, not two. Expected orders always carry the
  authoritative price; `price_source` records whether it was quoted, derived (no quote) or authoritative (after a
  mismatch).
- A missing quote uses the authoritative price, labeled derived. Merchandise subtotal is the only supported total;
  a nonzero freight, tax, fee or discount is UNSUPPORTED_TERMS. Zero-value charges are kept as evidence.
- A missing requested date is allowed and stays absent. Date-only values are dates; timestamps are UTC.
- Reference facts older than 300 seconds at approval are stale (VALIDATION_STALE).

## 3. Input contracts

- **Spreadsheet template:** `fixtures/templates/harbor-order-template.xlsx`. One sheet named `Order`, one header
  row, ten columns: Customer Reference, PO Number, Ship-To Reference, Requested Date, Customer Item Reference,
  Description, Quantity, Unit, Quoted Unit Price, Currency. Identifiers are text cells so leading zeros survive.
  Order-level columns must agree across populated rows. Blank price and date are allowed. A formula in a required
  column rejects the file (AT-05); its cached value is never trusted.
- **PDF:** text-based only, parsed with pdfplumber; character boxes are the page locators. Image-only and
  encrypted PDFs are rejected before any model call.
- **Email:** stdlib `email` for .eml; locators are character offsets in the decoded body.
- **Limits** (IN-02): 10 MiB per file, 25 MiB per case, 5 attachments, 25 PDF pages, 100 lines, 50 MiB
  decompressed .xlsx. Values live in `reference/v1/profile.yaml`.

## 4. Stack, hosting and auth

Recorded as ADRs 0001-0006 from the epic decision log: React/TypeScript, FastAPI/Pydantic, Postgres (Neon) on
Fly.io; Okta OIDC; S3 (MinIO locally); a Postgres jobs table with SKIP LOCKED; a separate sandbox ERP service and
database; stdlib email / pdfplumber / openpyxl with a Python check on every quoted evidence span.

## 5. Model, cost budget and cost KPIs

- **Models:** `claude-sonnet-5-5` for extraction; `claude-haiku-5-5` for bounded candidate ranking. The Gate 0
  spike also runs Haiku 5.5 as the extractor on the development cases; if it meets the field-extraction target, it
  becomes the extractor by a recorded decision (ADR 0009).
- **Settings:** effort set explicitly (proposed `medium`; the spike measures `low` vs `medium`), structured output,
  no tools, at most 2 extraction attempts and 1 matching pass per unresolved batch.
- **Ceiling:** $0.25 per intake including retries and cache (PRD 2.1). A call whose worst case would cross the
  ceiling is not sent; the case goes to technical hold.
- **Estimate, not a result:** about $0.08-0.14 per Sonnet extraction attempt for the 10-line, 5-page reference
  intake, most of it output and thinking tokens; worst case near the ceiling only when both attempts run with
  heavy thinking. Prices: `config/model_prices/2026-12-08.yaml`.
- **KPIs** (tracked in Datadog by RC1-754; the application's own per-attempt cost record is the source of truth):
  - *Cost per intake:* all model calls for a case, retries and cache included; p50 and p95 against $0.25.
  - *Cost per confirmed order:* total model spend divided by orders confirmed in the sandbox ERP.
- **Efficiency levers, each measured at the spike:** text with locators instead of page images; prompt caching
  of the system prompt and schema; explicit effort; the retry cap; Haiku vs Sonnet extraction.

## 6. Proposed release targets (PRD 2.1, unchanged)

| Measure | Target |
|---|---|
| Field extraction | >= 98% exact normalized accuracy on required observable fields, per-field scores published |
| Product resolution | >= 95% correct top candidate on resolvable lines; >= 99% precision when presented as unambiguous |
| Blocking exceptions | 100% recall on must-pass fixtures; >= 95% on the broader held-out set |
| Submission correctness | 0 unapproved, payload-divergent or duplicate remote creates in the fault suite |
| Outcome truthfulness | nothing shown as submitted without a confirmed destination ID and matching receipt |
| Operational budget | p95 intake-to-review under 60 s and at most $0.25 per 10-line, 5-page intake |
| User experience | every required review action keyboard-operable |

## 7. Corpus and split

- RC1-740 ships 15 representative canonical cases (5 per customer; 12 development, 3 held out) covering clean,
  ambiguous and invalid outcomes. The full 160 + 80 corpus is RC1-751's.
- Canonical expected orders are written first, by hand, in `eval/canonical/`; documents are rendered from them
  into `fixtures/` by `scripts/render_fixtures.py`. Manifests in `eval/manifests/` pin every case and artifact by
  SHA-256 and are frozen as of 2026-12-08.
- **Held out:** layouts `po-compact` (PDF) and `reply-thread` (email); alias family `cv-art` (the district's
  art-supply codes). None appear in development cases or prompt tuning. If a held-out case informs a prompt
  change, it moves to development and a new held-out replacement is written; its original result is kept.
- Application code cannot read `eval/` (`tests/test_boundary.py`).

## 8. Retry contract (SU-08, unchanged)

Backoff starts at 5 s, doubles with jitter, caps at 300 s; 8 dispatch attempts within 30 minutes, then technical
hold with the known or unknown outcome preserved. Retry-After is honored. A new key is never minted for an
uncertain prior outcome.

## Change log

- 2026-12-08: initial proposal (RC1-740).
