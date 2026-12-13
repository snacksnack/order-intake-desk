# RC1-809 Phase 1: inventory and plan for `heldout-3`

Status: Phase 1, for review with ADR 0041 (Proposed). Nothing has been authored, and no model was called.

`heldout-3` is the fresh held-out set that G4 needs (ADR 0040). R3 is its one scored run. This file says what exists
to build on, what has to change, and the plan that ADR 0041's questions decide.

## 1. What carries over from `heldout-2`

The machinery is reusable. `docs/rc1-783-inventory.md` describes it in full; the short form:

- **Answers first.** The generator writes `eval/canonical/<id>.json` with the expected outcome, lines and
  `exceptions[]`. Expected values come from `reference/v1` by Decimal arithmetic in the generator, not from
  `harbor/`. Then the source text is derived from the answer, with the recipe applied.
- **Rendering.** `scripts/render_fixtures.py` renders `po-compact` (paged form, charges and notes when the source
  has them) and writes the manifest. `--check` proves every byte.
- **Email field gold.** The generator writes it to `eval/extraction/<split>/` (ADR 0034 rev 4 D5).
- **Annotation diagnostic.** `scripts/heldout_2_review.py` runs the deterministic resolver and validator on each
  case's perfect extraction and lists every disagreement with the answer. It never edits an answer.
- **Freeze.** A hash pin in `tests/test_freeze.py`, a Gate 0 change-log entry, and a CI `--check` step.
- **Run.** `tests/integration/paid/test_heldout_run.py` reads a frozen config (`eval/heldout/config-*.json`):
  versions, manifest hash, cap, worst case, known gaps, `stops_at`. The scorer reads the manifest path from it.

## 2. What has to change (Phase 2, no behavior change to the app)

| Where | Today | Change |
|---|---|---|
| `scripts/render_fixtures.py:39` | `FROZEN_BY_SPLIT` knows `dev`, `heldout`, `heldout-2` | Add `heldout-3` with its freeze date |
| `scripts/render_fixtures.py:400` | `held = "heldout-2" if ... else "heldout"` | Any `heldout-N` split names itself; `dev`, `heldout` and `heldout-2` manifests stay byte-identical |
| `scripts/heldout_score.py:_gold` | Reads email gold only for `split == "heldout-2"` | Read `eval/extraction/<split>/` for any `heldout-N`; R1 and R2 scores re-render byte-identical |
| `scripts/heldout_score.py --out` | Defaults to `docs/heldout-report.md` (R1's) | R3's config names `docs/heldout-3-report.md`; no default change |
| Generator | `scripts/gen_heldout_2.py` (seed 783, hand specs inline) | New `scripts/gen_heldout_3.py`, seed 809. Shared helpers may move to a common module only if `gen_heldout_2.py --check` stays byte-identical |
| Diagnostic | `scripts/heldout_2_review.py` | Takes the split as an argument, or a `heldout_3_review.py` beside it |
| Tests and CI | `tests/test_heldout_2.py`, one `--check` step | `tests/test_heldout_3.py` (floors below, PO uniqueness across all splits, no informal name resolves); a `gen_heldout_3.py --check` step |

No code under `harbor/` changes for `heldout-3`.

## 3. Sizing

The scorer gives a verdict on the exact one-sided 95% (Clopper-Pearson) bound. To establish recall of at least 95%:

| Misses | Expected blockers needed |
|---|---|
| 0 | 59 |
| 1 | 93 |
| 2 | 124 |
| 3 | 153 |
| 4 | 181 |

`heldout-2` had 74, so one miss was already too many. R2 missed 3.

The bound treats each blocker as independent, but blockers in one case share one model reading. So the plan caps
each case at 2 expected blockers and reports case-level recall beside the blocker figure.

## 4. Composition plan (ADR 0041 Q1, Q2)

200 cases: IDs `LF-201..LF-300` (PDF `po-compact`, law firm CUS-1001, uploaded) and `DG-201..DG-300` (`reply-thread`
email, dental group CUS-1003, pasted). They cannot collide with any existing ID.

| | PDF | Email | Total |
|---|---|---|---|
| Clean, expected `ready` | 20 | 20 | 40 |
| of which near misses (should not block; see below) | 6 | 10 | 16 |
| Adversarial, otherwise clean (`ready`) | 3 | 3 | 6 |
| With expected blockers (`needs_review`) | 77 | 77 | 154 |
| Reference size (5 pages, 10 lines) | 20 | 0 | 20 |

**Near misses** are clean cases written close to a blocking rule: a written-out date, an "x3" or "3x" quantity, two
offices named where only one receives the delivery, a past quote at the current price. They measure false blocks,
the other side of each rule fixed since R2.

**Expected blockers**, counted as `(code, line, field)` the way the scorer counts them:

| Type | PDF | Email | Total | How |
|---|---|---|---|---|
| AMBIGUOUS_PRODUCT | 8 | 18 | 26 | PDF: discontinued codes. Email: new informal names (none from `heldout-2`) |
| PRICE_MISMATCH | 20 | 0 | 20 | Stale quoted price |
| TOTAL_MISMATCH | 18 | 0 | 18 | Line amounts and subtotals that do not reconcile |
| SOURCE_CONFLICT | 0 | 18 | 18 | A reply changes a quantity, a product or the office |
| PO_MISSING_OR_COLLISION | 0 | 10 | 10 | No PO in the email |
| UNKNOWN_UNIT | 4 | 8 | 12 | A unit the product's packaging lacks |
| INSUFFICIENT_STOCK | 6 | 6 | 12 | Above on-hand for low-stock SKUs |
| ADDRESS_UNRESOLVED | 4 | 8 | 12 | An address not on file, or no office named |
| UNSUPPORTED_TERMS | 10 | 6 | 16 | PDF: 8 nonzero charges, 2 split deliveries in notes. Email: 6 split deliveries |
| INVALID_QUANTITY | 6 | 6 | 12 | Zero, a fraction of a whole pack, a dimension-like size written as the quantity |
| REQUESTED_DATE_UNSUPPORTED | 4 | 10 | 14 | Vague or relative timing |
| **Total** | **80** | **90** | **170** | **11 types, each at least 10** |

- Floor: 153 expected blockers (3 misses still establish 95%) across all 11 types. The plan leaves 17 for
  annotation corrections.
- At most 2 expected blockers per case, so about 16 of the 154 blocked cases carry two.
- Lines: 20 reference-size cases at 10 lines, and 180 cases at 1-8 lines (mean about 4). That is about 900 lines;
  the floor is 600.
- The areas R2 missed (dates, split deliveries) are weighted near the other types, not above them. The pooled
  recall is what G4 reads, so over-weighting a just-fixed rule would tilt it. The per-type table in the report
  shows each rule on its own.

## 5. Authoring firewall (ADR 0041 Q3)

PRD 17.1: "A test authored to match the implementation is insufficient." The rules fixed since R2 were written in
the session that wrote this plan, so authoring happens in a **fresh session** from the brief in ADR 0041. Until the
manifest is frozen, the authoring session does not open:

- `harbor/dates.py`, `harbor/shipping.py`, `harbor/resolution.py`, and the cue and quantity code in
  `harbor/validation.py` and `harbor/corrections.py`;
- `tests/test_requested_dates.py`, `tests/integration/test_requested_dates.py`, `tests/test_split_shipments.py`,
  `tests/test_quantity_parity.py`;
- ADRs 0036 to 0039, and the misses table in `docs/heldout-2-report.md`.

It writes the answers from the PRD, `reference/v1` and the Gate 0 rules (`docs/gate-0.md` sections 1-2). It may
run the app (the diagnostic runs the validator as a black box). It may read the `heldout-2` generator for its
helpers.

Two mechanical checks back the firewall up, run once before the freeze:
- no edge phrase (dates, split deliveries, quantity forms, informal names) appears verbatim in `harbor/`, `tests/`,
  `docs/adr/` or the `heldout-2` sources;
- every diagnostic disagreement stays in the annotation pack. A case is never reworded to make the pipeline agree.
  A disagreement is decided against the business rule, as D8 was for R2.

## 6. Spend (ADR 0041 Q5)

- Worst case per case (2 attempts at reference-size caps): $0.01255 (ADR 0034 section 7).
- 200 cases: worst case $2.51. Proposed cap **$3.00**.
- Expected from R2's actual cost per case: about $0.40.

## 7. Known gaps, recorded before any authoring

- Spreadsheet (.xlsx) and uploaded .eml are not exercised: both wait on RC1-755. The school district and `cv-art`
  stay unmeasured. Pasted email still carries no sender (D4).
- DOCUMENT_INSTRUCTION is not scored (RC1-788). The 6 adversarial cases are scored by their effect only (D7).
- The review screen has no remedy for a split-delivery blocker yet (RC1-807). R3 stops at review readiness, so
  it is not affected.
