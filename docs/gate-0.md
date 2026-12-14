# Gate 0: contract freeze

Status: **Gate 0a approved** (RC1-740, 2026-12-08, baseline ad9e8da); Gate 0 complete pending the spike. Approval happens in two steps; see "Approval stages" below. After a
step is approved, a change to anything it covers is a versioned decision with a reason, recorded in the change log,
never a silent edit after results are known (PRD section 1).

## Approval stages

**Gate 0a: business rules and experiment design (approve on RC1-740).** Covers sections 1-3, 4, 7 and 8, the
reference baseline `reference/v1`, the seed corpus and split, and the spike protocol and decision rules in section
5 and ADR 0009. Approval freezes these. `tests/test_freeze.py` pins the reference manifest and both split manifests
by SHA-256, and the approving commit is recorded in the change log so the baseline stays retrievable.

**Gate 0 complete (after the spike).** Needs this evidence:

| Evidence | Owner |
|---|---|
| Spike report on the 12 dev cases, 3 repeats per model and effort: field accuracy, evidence validity, false fills and abstentions, must-pass exceptions, latency p50/p95, token distributions, cost per intake p50/p95/max | RC1-742: done, `docs/spike/gate0-extraction-spike.md` |
| Token caps calibrated from that report (p99 + 20%) with the allocation invariant still holding | RC1-742: done, projected per page and per line (ADR 0009 amendment) |
| ADR 0009 accepted: extractor model and effort chosen by its decision rule | Reid: accepted 2026-12-08 (PR #2, 9b45ca9) |
| Price table re-verified on the spike date; thinking-token billing confirmed from usage | RC1-742: prices verified 2026-12-08; thinking counted in output tokens; Console billing matches the ledger (Reid, 2026-12-08) |
| Extraction contract schema examples (EX-01) | RC1-742: done, `docs/schemas/` |
| Sandbox ERP adapter contract (section 12: capabilities, create, lookup, structured rejection) | RC1-748: done, `docs/sandbox-erp-contract.md` (ADR 0012) |
| `config/targets.yaml` and `config/model_budget.yaml` moved from proposed to frozen | Reid |
| Full corpus design (160 dev + 80 held out, categories, layouts) frozen before any held-out run | RC1-751: `heldout-2` design frozen in ADR 0034 section 2 (Reid's review, 2026-12-11), before run R1; documents are RC1-783 |

The 15 seed cases exercise the rules and the pipeline. They are too few to establish any release-quality target;
release quality is judged on the full held-out corpus at G4.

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
- A line with no unit written takes one only from the customer's item mapping or a written pack count ("500 ct",
  "500 count", "500-count") that equals exactly one packaging row; otherwise it is UNKNOWN_UNIT (PRD 3.1): no base-unit
  or price-unit default. A quantity that is not one positive number is INVALID_QUANTITY on any line, resolved or not,
  beside UNKNOWN_UNIT when both fail. When only the unit is missing, stock is checked at its floor (count times the
  smallest pack). On an unresolved line, a unit some candidate lacks stays UNKNOWN_UNIT (AT-07). ADR 0044.
- **Document arithmetic (TOTAL_MISMATCH)** uses only what the document states, in two steps
  (`harbor.money.check_document_arithmetic`):
  1. Each stated line amount is checked against quantity x quoted price, computed exactly and rounded half-up.
     When the quantity and price are in different units (3 boxes at $0.80 per pen), both convert through the
     product's packaging first. A line off by more than $0.01 is TOTAL_MISMATCH on that line, so "2 x $10 = $30;
     subtotal $30" is caught even though its subtotal agrees.
  2. The stated subtotal is reconciled against the sum of the stated line amounts (a line with no stated amount
     contributes its calculated amount). A difference over $0.01 is TOTAL_MISMATCH on the header, which is also
     how an omitted line shows up. If any line has neither a price nor an amount, the subtotal is unverifiable,
     and unverifiable is not a pass.
- **Authoritative pricing (PRICE_MISMATCH)** is separate: a quoted price that differs from the customer's price is
  PRICE_MISMATCH only. A stale quote with correct arithmetic raises one blocker, not two. Expected orders always
  carry the authoritative price; `price_source` records whether it was quoted, derived (no quote) or authoritative
  (after a mismatch).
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

## 5. Model, cost budget and cost KPIs (experiment design; values proposed)

Values live in `config/model_budget.yaml` and are executable: `harbor/cost.py` computes cost per call and runs the
pre-call guard, and `tests/test_cost.py` checks the allocation. Prices: `config/model_prices/2026-12-08.yaml`,
verified against Anthropic's pricing page on 2026-12-08, including cache writes, cache reads and Haiku's
long-context tier.

- **Models:** Haiku 5.5 at effort medium extracts, chosen by ADR 0009's rule at the spike (Sonnet 5.5 was the
  starting default and stays the fallback); Haiku 5.5 would rank bounded candidates, but no ranking call exists
  yet (RC1-743 measured none needed; see the change log).
- **Ceiling:** at most $0.25 per reference-size intake (10 lines, 5 pages), as PRD 2.1 states: one case budget
  covering every run, attempt, retry and cache write for that case. It is a hard cap, not a percentile target.
  Larger intakes scale the case cap by max(1, pages/5, lines/10), up to 10x ($2.50 at 25 pages or 100 lines);
  the scaling is our addition, outside the PRD target, and larger intakes are reported by size band.
- **Per-call caps (calibrated at the spike):** extraction prefix 3,800, input 10,000, output 9,600 tokens
  including thinking; ranking prefix 2K, input 10K, output 2K (uncalibrated until ranking exists). Input and output caps scale with the intake.
- **Allocation and guard:** a call is sent only if its worst case (prefix billed as a cache write, every token at
  its cap) fits in what remains of the case cap. The ranking pass is reserved at its own worst case. A retry's
  output cap shrinks to fit, and if fewer than 3,000 output tokens fit, the case goes to technical hold. The
  invariant is that a worst-case first attempt ($0.150) plus the ranking reserve ($0.00225) plus a minimum retry
  ($0.080) fits under $0.25.
- **Runs:** a resume from technical hold continues the same run. New evidence or an answered clarification
  starts a new run, which draws on what remains of the same case budget; there is no fresh allowance per run.
  At most 3 runs per case. A later run's extraction shrinks its output cap to fit, like a retry; if not even
  3,000 output tokens fit, no call is sent and the case goes to review for manual completion, with the reason
  recorded. How often that happens is a spike
  measurement.
- **Measured at the spike:** extraction cost per intake p95 $0.0026 with Haiku 5.5 medium, $0.038 with Sonnet 5.5,
  on one-page development documents. The earlier $0.08-0.14 Sonnet estimate assumed heavy thinking; Sonnet did
  not think on this task.
- **KPIs** (RC1-754; the application's own per-attempt cost record is the source of truth): *cost per intake*, p50
  and p95 tracked for efficiency over a trailing 7 days with at least 20 intakes, and any reference-size intake
  above $0.25 alerting at once as a guard defect; *cost per confirmed order*, total model
  spend divided by orders confirmed in the sandbox ERP.
- **Evaluation spend:** $10 total for the Gate 0 spike, $2 per invocation, enforced by a ledger that refuses a call
  whose worst case would cross either cap.
- **Efficiency levers, each measured at the spike:** text with locators instead of page images; prompt caching of
  the system prompt and schema; explicit effort; the retry cap; Haiku vs Sonnet extraction.

## 6. Proposed release targets (PRD 2.1; machine-readable in `config/targets.yaml`)

| Measure | Target |
|---|---|
| Field extraction | >= 98% exact normalized accuracy on required observable fields, per-field scores published |
| Product resolution | >= 95% correct top candidate on resolvable lines; >= 99% precision when presented as unambiguous |
| Blocking exceptions | 100% recall on must-pass fixtures; >= 95% on the broader held-out set |
| Submission correctness | 0 unapproved, payload-divergent or duplicate remote creates in the fault suite |
| Outcome truthfulness | nothing shown as submitted without a confirmed destination ID and matching receipt |
| Operational budget | p95 intake-to-review under 60 s; at most $0.25 per 10-line, 5-page intake, every intake, all runs included |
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
- No application source refers to `eval/` (`tests/test_boundary.py`, a source guard, not proof of isolation).
  Excluding `eval/` from application images and mounts is a packaging requirement checked on the built image
  (ADR 0008, RC1-741).

## 8. Retry contract (SU-08, unchanged)

Backoff starts at 5 s, doubles with jitter, caps at 300 s; 8 dispatch attempts within 30 minutes, then technical
hold with the known or unknown outcome preserved. Retry-After is honored. A new key is never minted for an
uncertain prior outcome.

## Change log

- 2026-12-08: initial proposal (RC1-740).
- 2026-12-08: review changes on PR #1. Two-step document arithmetic; Gate 0a vs Gate 0 complete; model budget moved
  out of the business profile into `config/model_budget.yaml` with token caps, allocation, scaling and run rules;
  price table completed; targets made machine-readable; baseline pinned by `tests/test_freeze.py`.
- 2026-12-08: second review. The $0.25 ceiling is case-wide across all runs, as in PRD 2.1 (the previous draft
  had made it per run); the cost target is a maximum, not a p95. §7 boundary wording matches ADR 0008.
- 2026-12-08: Gate 0a approved on review of PR #1. Reviewed baseline: ad9e8da681eb70968d3132f78510f8a1ce415faf.
  ADRs 0007 and 0008 accepted; ADR 0009 and `config/targets.yaml` stay Proposed until the RC1-742 spike.
- 2026-12-08: Gate 0 spike (RC1-742). Extractor Haiku 5.5 at effort medium by ADR 0009's rule; caps calibrated
  per page and per line (ADR 0009 amendment); `config/model_budget.yaml` at 0.2-spike. Run 1 superseded by a
  harness fix, kept in `eval/results/spike/`.
- 2026-12-08: ADR 0009 accepted after review of PR #2 (merged 9b45ca9): Haiku 5.5 at effort medium extracts;
  caps calibrated per page and per line. `config/model_budget.yaml` and `config/targets.yaml` freeze at Gate 0
  completion, which still needs RC1-748 and RC1-751.
- 2026-12-09: ranking not built (RC1-743, ADR 0014). Deterministic matching over the 36 frozen dev extractions
  left 0 wrong SKUs and no line a ranking call could fix. The ranking budget entry and reserve stay in
  `config/model_budget.yaml` unchanged; RC1-751's held-out evaluation decides whether ranking is ever added.
- 2026-12-09: validation `validate-1.0` (RC1-744, ADR 0015). No rule in this document changed. Two readings were
  made explicit: a quote is per order unit unless only the price-unit reading reconciles the stated amount or
  equals the customer's price (recorded on every check), and a past requested date is a warning, not a block.
  Freshness is enforced at approval against live ERP facts (RC1-759, RC1-747); snapshot facts are never fresh.
  Resolver `resolve-0.2` also matches a ship-to by street line and postal code.
- 2026-12-10: validation `validate-1.2` (RC1-763, ADR 0027). No rule in this document changed. Document arithmetic
  still uses only what the document states: a line a reviewer added or removed by instruction changes the order,
  never the document's arithmetic; a transcription line edit corrects what extraction read the document as stating.
- 2026-12-12: held-out corpus design (RC1-751, ADR 0034 section 2). This is a recorded deviation from PRD 17.1's
  160 + 80:
  - `heldout-2` has 80 cases, all in the frozen held-out layouts;
  - a new held-out alias family, `dg-informal`;
  - 10 reference-size cases;
  - no development growth, because nothing is tuned.

  Reid approved the design on 2026-12-11, before any held-out run. `eval/manifests/heldout.json` is unchanged. Its 3
  cases ran once as R1 (`docs/heldout-report.md`), with DG-05 reported apart as exposed. The `heldout-2` documents
  are RC1-783.
- 2026-12-12: `heldout-2` frozen (RC1-783, ADR 0034 revision 4). `eval/manifests/heldout-2.json` is pinned in
  `tests/test_freeze.py` (`f87dfb7f…`), at the annotation-review commit 670dab3b8aa925354df967588cb14da3c7b3fbc0.
  - 80 cases: 40 `po-compact` PDF and 40 `reply-thread` email delivered as pasted text, from seed 783 plus 16
    hand-authored. 74 expected blockers across 11 types, 22 clean, 4 adversarial, 327 lines, and 10
    reference-size cases.
  - **The annotation review was not independent.** Reid delegated the decisions to the authoring agent, which
    kept every annotation and fixed one wording (DG-132). The decisions and their reasons are in
    `docs/rc1-783-annotation-pack.md`.
  - `eval/manifests/heldout.json` is unchanged. No model has run on `heldout-2`. R2 (RC1-751, cap $1.25) runs on
    it once, after RC1-790 fixes the `po-compact` bill-to field gold.
- 2026-12-12: `po-compact` bill-to field gold corrected (RC1-790, ADR 0034 revision 5). `pdf_gold` expects
  `bill_to` missing for `po-compact`, because the layout prints no bill-to block. This changes the field gold of LF-05
  and the 40 `heldout-2` PDFs. No manifest, fixture, canonical answer or development gold changed: every hash in
  `tests/test_freeze.py` is unchanged. R1 was rescored from its stored record (31 of 32 fields as first published,
  31 of 31 plus 1 of 1 abstentions corrected). R2 has not run.
- 2026-12-12: R2 ran once on `heldout-2` (RC1-800; config `aab216d`, code `b51da12`). 80 of 80 recorded, $0.1653 of
  $1.25. Fields, SKU accuracy and SKU precision met their targets. Blocking-exception recall (71 of 74) is not
  established. Findings RC1-801..804. `docs/heldout-2-report.md`. G4 awaits Reid's decision.
- 2026-12-12: validation `validate-1.3` and identity `terms-3` (RC1-801, RC1-802, ADR 0036). Section 2's "a missing
  requested date is allowed and stays absent" now reads: allowed when the document states no delivery timing
  (a deterministic scan of the parse, `date-cues-1`), or when a reviewer records that none was requested. A
  written-out date ("January 17, 2027") is a date, and the order carries it as ISO. The prompt, schema, parser and
  every frozen manifest are unchanged; no model was called. **Exposure:** DG-101..103, 117, 129 and 132 are exposed
  for the requested-date rule, because the scan's terms were written after their phrases were published in R2's
  report. Any later reading of `heldout-2` reports them apart for that rule. The manifest stays frozen.
- 2026-12-12: resolver `resolve-0.3` and validation `validate-1.4` (RC1-806, ADR 0038). A quantity may carry one
  multiplier ("x3", "3x", "×3"), read as the number; "3x5" still blocks. The field scorer reads the same forms
  (`score-fields-2`, RC1-804, ADR 0037). The prompt, schema, parser, gold and every frozen manifest are unchanged; no
  model was called. **Exposure:** DG-114, 115, 116, 118 and 120 are exposed for the quantity rule, because it was
  written from their "x3"/"x2" lines published in R2's report. Any later reading of `heldout-2` reports them apart
  for that rule. The manifest stays frozen.
- 2026-12-12: validation `validate-1.5` and split cues `ship-cues-1` (RC1-803, ADR 0039). A request to split
  delivery across sites is unsupported (PRD section 3): it raises UNSUPPORTED_TERMS, which an address selection does
  not clear; a reviewer's `confirm_single_delivery` with evidence, or rejection, does. The prompt, schema, parser,
  gold and every frozen manifest are unchanged; no model was called. **Exposure:** DG-140 is exposed for the split
  rule, because it was written from its phrase published in R2's report. Any later reading of `heldout-2` reports it
  apart for that rule. The manifest stays frozen.
- 2026-12-13: G4 verdict on R2 (RC1-808, ADR 0040). Reid delegated the call to the builder. **G4 is not passed and
  stays open**: blocking-exception recall is not established (71 of 74). No target, scope or frozen manifest
  changes, and recall is not rescored on `heldout-2`, whose exposed cases informed RC1-801..806. G4 can close only
  on a fresh held-out set run once (RC1-809), sized to establish recall with a few misses.
- 2026-12-13: `heldout-3` frozen (RC1-809, ADR 0041 accepted). `eval/manifests/heldout-3.json` is pinned in
  `tests/test_freeze.py` (`3aa680eb…`), at the annotation-review commit d0ac1bebbdc5744b4edebae340b59a5acf769e84.
  - 200 cases: 100 `po-compact` PDF (LF-201..300) and 100 `reply-thread` email delivered as pasted text
    (DG-201..300), from seed 809. 173 expected blockers across all 11 types (floor 153), at most 2 per case, 40
    clean (17 near misses), 6 adversarial, 910 lines and 20 reference-size cases.
  - **Neither the phrases nor the annotation review is independent.** The 62 edge phrasings were written by a
    separate agent with no repository access (Reid declined to write them) and are used verbatim; two were
    rejected (G17, G19). Reid deferred the pack's decisions to the builder, which kept every annotation. The
    questions, the 19 diagnostic disagreements and each decision are in `docs/rc1-809-annotation-pack.md`.
  - The firewall check found no used phrase in `harbor/`, `tests/`, `docs/adr/` or the `heldout-2` sources.
  - Every other manifest is unchanged. No model has run on `heldout-3`. R3 (RC1-809, cap $3.00) runs on it once.
- 2026-12-13: R3 ran once on `heldout-3` (RC1-809; config committed in PR #79, code `a1df338`). 200 of 200 recorded,
  $0.4314 of $3.00, 47 minutes. Fields (5397 of 5409), SKU accuracy (878 of 881), SKU precision (878 of 878) and
  the reference-size profile met their targets. **Blocking-exception recall is not established** (163 of 173).
  G4 is not passed and stays open (ADR 0040's rule, ADR 0041 decision 4). No blocked order was approvable; 4 clean
  orders were held. The misses are email split requests without halves or counts (4), vague timing read as missing
  (2), lines with no unit (1) or not a count (2), and one authoring defect (DG-251), counted as it stands.
  `docs/heldout-3-report.md`.
- 2026-12-13: validation `validate-1.6` and split cues `ship-cues-2` (RC1-810, ADR 0042). A split stated without
  halves or counts is still a split: strong wording ("split it between both offices", "divide evenly") raises
  UNSUPPORTED_TERMS whenever ship-to was not read as one present site, and weak wording ("everything else", "most of
  it") still needs two or more cited sites. An address pick still does not clear it. The prompt, schema, parser,
  gold and every frozen manifest are unchanged; no model was called. **Exposure:** DG-217, 230, 278 and 284 are
  exposed for the split rule, because it was written from their phrases published in R3's report. DG-253, 281,
  LF-262 and 269 (caught splits) and DG-260, 271, 254 and 206 (single-site near misses D1-D4) were replayed against
  it and are tested verbatim, so they are exposed for the split rule too. Any later reading of `heldout-3` reports
  these 12 apart for that rule. heldout-3 is not rescored, and G4 still needs a fresh held-out run. The R3 report's
  DG-206 row, which quoted D1, now quotes D4 (no count changes).
- 2026-12-13: validation `validate-1.7`, date cues `date-cues-2` and identity `terms-4` (RC1-811, ADR 0043). Section
  2's missing-date rule now also reads timing stated without a delivery word ("whenever your truck is next out",
  "before the holidays", "Thursday or Friday, either one works"), with weak wording ("that week", "tomorrow") counted
  only beside a delivery word; "deliver there" is place-only; a `missing` date whose model note quotes timing blocks.
  A written-out date with ordinal words ("June first, 2027", "the fourteenth of January, 2027") is a date. The prompt,
  schema, document parser, gold and every frozen manifest are unchanged; no model was called. **Exposure:** the rule
  was written after reading heldout-3's phrase list and R3's report, and replayed against R3's drafts
  (`docs/rc1-811-replay.md`), so 60 heldout-3 cases are exposed for the requested-date rule: the 46 with gold outcome
  `ready` and the 14 vague-date cases (A1-A14), including DG-292, 231, 206, 249 and 274, which are tested verbatim.
  The replay's one false-cue class (a returns clause on LF-210, 263, 275, 277 and 286) was fixed as a class, not a
  phrase. Any later reading of `heldout-3` reports these 60 apart for that rule. heldout-3 is not rescored, and G4
  still needs a fresh held-out run.
- 2026-12-13: resolver `resolve-0.4` and validation `validate-1.8` (RC1-812, ADR 0044). Section 2 gains the missing-unit
  rule: a written pack count names the unit, nothing else defaults it; the quantity is checked before the unit and
  without a product; both blockers show; a missing unit's floor can fail stock. AT-07 is unchanged, so an informal
  name with a unit some candidate lacks still raises UNKNOWN_UNIT. The prompt, schema, parser, gold and every frozen
  manifest are unchanged; no model was called. **Exposure:** the rule was written from R3's report and records, and
  all 200 heldout-3 drafts were replayed against it (`docs/rc1-812-replay.md`), so all 200 are exposed for the unit
  and quantity rule; DG-212, 239, 264, 286, 293, 207, 215, 221, 268 and 277 are tested verbatim. Any later reading of
  `heldout-3` reports them apart for that rule. heldout-3 is not rescored, and G4 still needs a fresh held-out run.
- 2026-12-13: `heldout-4` frozen (RC1-815, ADR 0045). `eval/manifests/heldout-4.json` is pinned in
  `tests/test_freeze.py` (`32021721…`), at the annotation-decision commit a56c1a33d66504bcc4728551482ffccb913f52e9.
  - 300 cases: 150 `po-compact` PDF (LF-401..550) and 150 `reply-thread` email delivered as pasted text
    (DG-401..550), from seed 815. 300 expected blockers across all 11 types, each at least 20 (floor 260); 60 clean
    (30 near misses), 9 adversarial, 1271 lines and 30 reference-size cases.
  - **The case cap.** At most 2 blockers per case, except LF-515, which carries 3. The pack's X6 decision added
    an unverifiable-subtotal TOTAL_MISMATCH to that case's two line blockers. The case was kept and not reworded.
  - **Independence.** The 132 edge phrasings were written by a separate agent with no tools and no repository
    access, and are used verbatim. Ten were rejected and none was reworded: eight had firewall hits, "batteries" is
    a catalog word, and "the yellow paper" names one product. Reid deferred the pack, so a separate agent decided
    its 12 items. That agent's only input was one brief (`eval/heldout/decision-brief-heldout-4.md`) and its answer
    is kept verbatim (`eval/heldout/decisions-heldout-4.md`). It kept 11 annotations and changed X6. All of this is
    independent of the builder session but not of Claude, and none of it is human-reviewed. The pack is
    `docs/rc1-815-annotation-pack.md`.
  - Every other manifest is unchanged. No model has run on `heldout-4`. R4 (RC1-815, cap $4.50) runs on it once.
    It is G4's last attempt.
- 2026-12-14: R4 ran once on `heldout-4` (RC1-815; config committed in PR #90, code `64342b3`). 300 of 300 recorded,
  $0.6293 of $4.50. **G4 closes as not met:** blocking-exception recall was 289 of 300 (96.3%), bounds 94.0% to
  97.9%, so 95% was not established. This was the last attempt (ADR 0045). No further held-out set will be built
  for G4, and `heldout-2` and `heldout-3` are not rescored.
  - Field extraction (7694 of 7708), SKU top candidate (1231 of 1234), SKU precision (1231 of 1231) and the
    reference-size profile (30 of 30) met their targets.
  - The 11 misses were 5 vague timing phrases read as no date, 4 split requests not held, and 2 predicted unit
    misses.
  - 4 orders that needed review came out approvable.
  - Independence limits as in the freeze entry. Details: `docs/heldout-4-report.md`.
  - No rule changed. A later change built from these cases is development and does not reopen G4.
