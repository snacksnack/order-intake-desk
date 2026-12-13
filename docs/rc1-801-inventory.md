# RC1-801 + RC1-802 requested-date inventory

Inspected before drafting ADR 0036. Base: `afcf79f` (current `origin/main`, PR #68 merged), 2026-12-12. No code,
prompt, threshold or config changes. No model calls.

**Sources read:** the business rules (`docs/gate-0.md`), ADR 0015 and ADR 0034 (D8 and the R2 section), the
validator, the extraction prompt, the evidence check, identity and submission code, the scorer, and the 12
development cases (`eval/manifests/dev.json`: their fixtures and `eval/extraction/*` gold).

**Held-out material not opened:** `eval/canonical/*-1NN.json`, `eval/extraction/heldout-2/`, `fixtures/DG-1NN` and
`LF-1NN`, `eval/results/heldout/run-*`, and the annotation pack (`docs/rc1-783-annotation-pack.md`, which quotes
held-out text). The DG-05/LF-05/SD-05 R1 cases were not opened either. Figures and the quoted phrases below come from
`docs/heldout-2-report.md` and the two Jira tickets.

## 1. The rule as written

- `docs/gate-0.md:69`: "A missing requested date is allowed and stays absent. Date-only values are dates."
- ADR 0015 (`validate-1.0`): the requested date is ISO or absent. A past date is a warning, not a block (also
  `gate-0.md:183`).
- ADR 0034 rev 4 D8 settled how held-out answers read the rule: "December 21, 2026" **is a date** (no blocker
  expected), and a vague date ("end of next week") **expects** REQUESTED_DATE_UNSUPPORTED.

Two different things are called "missing" today, and the code cannot tell them apart:
- the source states no delivery timing (allowed, stays absent);
- the source states delivery timing the model did not report as a value (RC1-801).

## 2. How a requested date flows today

| Step | Where | What it does |
|---|---|---|
| Extraction | `harbor/extraction/prompt.py:33` | "po_date and requested_date: ... as written." Copied verbatim, never normalized |
| Evidence check | `harbor/extraction/evidence.py:26-42` | A present value must appear, case-folded and whitespace-normalized, inside its quotes, or it fails `VALUE_NOT_IN_QUOTES` |
| Withhold | `harbor/extraction/evidence.py:61-80` | A failed value is cleared and its status set to `unverified` (`schema.py:17`). The validator then blocks it as `unknown` |
| Validate | `harbor/validation.py:584-609` | `missing` passes ("stays absent"). `contradictory` is SOURCE_CONFLICT. `present` must fully match `\d{4}-\d{2}-\d{2}`, otherwise blocking REQUESTED_DATE_UNSUPPORTED. Past ISO is a warning |
| Order | `harbor/validation.py:528-531` | `order.requested_date` is the **raw text** whenever the field is present, even text that just failed the check |
| Identity | `harbor/identity.py:178`, `:247` | Duplicate and amendment terms compare `(status, raw text)` |
| Corrections | `harbor/corrections.py:111-117` | A reviewer's `set_field requested_date` must be ISO |
| Submission | `harbor/submission.py:173`, `sandbox_erp/contract.py:85` | `date | None` in the ERP payload |
| Scorer | `scripts/heldout_score.py:179` | Compares `order.requested_date` to the canonical ISO date |

The validator is pure over the revision payload (ADR 0015). It never sees source text, so it cannot know a
`missing` field was stated in the document.

## 3. What R2 showed (figures only)

| Finding | Cases | Mechanism |
|---|---|---|
| RC1-802 | DG-101..103 | Present, written out ("January 17, 2027"): the regex at `validation.py:594` fails, so blocking. 3 of 26 clean cases falsely blocked; the only wrong outcomes |
| RC1-801 | DG-117, DG-132 | The model returned `missing` for a vague date. `validation.py:586` passes it. Held only by other blockers |
| (works) | DG-129 | Present, vague ("by end of next week"): blocked. But the order carried the raw text (`'by end of next week' != None`), from `validation.py:530` |

Totals for this code: REQUESTED_DATE_UNSUPPORTED expected 3, found 1, raised 4.

## 4. Development coverage

| Case | Source | Gold `requested_date` |
|---|---|---|
| LF-01, LF-03, LF-04 | PDF line `Requested Delivery: 2026-12-14` (ISO) | ISO value |
| LF-02 | No delivery line printed | missing |
| SD-01..03 | `Requested Date` column, date cells | ISO value |
| SD-04 | `Requested Date` **header present, cells blank** | missing |
| DG-01..04 | No delivery wording in any body | missing |

- **No development case has a written-out date or a vague date.** Neither finding can be tested on development data
  today. `tests/test_validation.py:241-248` covers ISO, past ISO and present "next Tuesday" only.
- Cases that would trip a naive source-text guard:
  - SD-04: the column label "Requested Date" with blank cells. A label is not a statement.
  - DG-03: the forwarded header `Date: Wed, Dec 2, 2026 at 5:40 PM` is a date, not a delivery request.
  - DG-04 message 2: `On Fri, Dec 4, 2026 at 10:02 AM Dana Whitfield wrote:` is a reply attribution.
  - LF-04: `Notes: Rush delivery.` is delivery-timing wording, but the case also states an ISO date.

## 5. Constraints on any fix

1. **A prompt that normalizes to ISO cannot fix RC1-802.** "2027-01-17" is not inside the quote "January 17, 2027",
   so the evidence check withholds it (`unverified`), which still blocks. Relaxing the evidence check for dates
   would weaken the one guarantee that a value came from the document.
2. **A prompt that says "ISO or missing" would reopen RC1-801.** It invites the model to drop exactly the vague
   dates RC1-801 is about. This is the coupling the ticket pair names.
3. **Any prompt change** bumps `prompt_version`. Under PRD 17.1 the held-out cases it was built from move to
   development, and the R2 extraction figures stop describing the shipped prompt.
4. **A source-text guard must sit where the parse is.** That is the extraction worker (`harbor/worker.py`, which
   already derives DOCUMENT_INSTRUCTION from the parse at `:245-251`), not the validator. Its result must be
   recorded in the revision payload so validation stays pure and replayable.
5. **The order must never carry unparsed text.** `validation.py:530` lets a blocked vague string into
   `order.requested_date`. It is never submitted (the case is blocked), but it is what the approval panel and the
   scorer read.
6. **Identity compares raw text.** Once written-out dates are accepted, "January 17, 2027" and "2027-01-17" would
   look like different terms on an amendment.
7. **Exposure.** The vague-date phrases are now public in the report and tickets, and RC1-783's plan
   (`rc1-783-inventory.md:126`) lists the authoring templates. Any wording list built now is informed by them. The
   six date cases cannot measure a fix built after reading the report.
