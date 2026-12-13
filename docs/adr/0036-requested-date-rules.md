# 36. Requested-date rules: written-out, vague and unreported dates

Status: Accepted (RC1-801 + RC1-802, revision 2; Q1-Q9 approved by Reid as recommended, 2026-12-12). Amends ADR
0015's requested-date rule. Implemented in `harbor/dates.py`, `harbor/validation.py` (`validate-1.3`),
`harbor/identity.py` (`terms-3`), `harbor/corrections.py`, `harbor/revisions.py` and `harbor/worker.py`; tests in
`tests/test_requested_dates.py` and `tests/integration/test_requested_dates.py`.
Amended by ADR 0043 (RC1-811, 2026-12-13): the date reader also takes ordinal words ("June first, 2027"), cues are
`date-cues-2` (timing without a delivery word, in strong and weak tiers; "deliver there" is place-only), and a
`missing` date whose model note quotes timing blocks (`validate-1.7`).

Revision 2 records what implementation settled:
- **Where the cues live.** In the revision payload only (`payload["date_cues"]`), not in a new extraction-result
  column, so no migration. Revision 1 gets them from the worker; every later revision copies its parent's (a
  correction, a carry-forward, an applied amendment). A carried-forward amendment is reviewer evidence, not a new
  extraction, so it adds no cues.
- **How the section 3 terms read in code** (`date-cues-1`):
  - "need(ed) by" allows up to three words between ("need these by Friday").
  - A delivery term followed only by a place ("deliver to the Harbor Street office", "Delivery address: ...") is not
    a cue unless a timing word follows (by, on, before, until, within, no later than).
  - "due" in payment wording ("payment due upon receipt", "due in 30 days") is not a cue.
  - The excluded message-header lines are From, Sent, Date, To and Cc, quoted or not, and "On ... wrote:". Subject
    lines count.
  - A PDF line is read across its columns, and a spreadsheet cell with its column's header cell, so a label in one
    segment and its value in the next still make one cue.
- **The "no requested date" decision** is a `set_field` on `requested_date` with `"value": null`, either basis. A
  transcription still needs a quote, but no value is checked against it. In the effective view the field is
  `missing`, with the reviewer as its source; the validator passes it with `detail.decided_by`. Recording it twice
  is NO_CHANGE. Only `requested_date` takes a null. The review screen shows it ("Not stated" plus the corrected
  badge). RC1-805 adds the screen action: "Record no requested date" on a REQUESTED_DATE_UNSUPPORTED blocker
  raised from date cues only (detail `cue_version`), next to "Correct Requested date". A date that was read but is not
  a date gets no such offer: it needs a date. The tray shows no value input for it, and a transcription still needs a
  quote.
- **Ruleset bump.** Readiness requires the current ruleset, so a draft case whose latest report is `validate-1.2`
  is not approvable until it is revalidated, as with every earlier bump. No bulk revalidation job or script ships
  (decided 2026-12-12, deferred to the builder by Reid): there is no deployed install, readiness already refuses
  approval with "Revalidate, then approve", and revalidating cannot add cues to an immutable revision, so a bulk run
  would only change the ruleset label. A revalidated older draft gains the written-date reading; per Q9 its
  missing-date check passes with `cues: not_computed`.
- **Q1 exposure** is recorded in the Gate 0 change log.

## Context
R2 (`docs/heldout-2-report.md`) found two faults in one field:
- **RC1-802:** a written-out date ("January 17, 2027") raises blocking REQUESTED_DATE_UNSUPPORTED. 3 of 26 clean
  cases were falsely blocked. These were R2's only wrong outcomes, and ADR 0034 D8 predicted them.
- **RC1-801:** a vague date ("end of next week") came back `missing` on 2 of 3 cases, so nothing blocked. Other
  blockers held both, but on an otherwise clean order the customer's date would be silently dropped. The order
  would also be approvable.

The [inventory](../rc1-801-inventory.md) found:
- The prompt copies dates as written, and the evidence check requires the value inside its quote (section 2).
- The validator is pure over the revision payload. It cannot tell "the source states no date" from "the model did
  not report the date the source states" (section 1).
- The order carries raw text for a present date, even one that failed the check. Identity compares raw text too
  (section 2).
- No development case has a written-out or a vague date (section 4).
- A prompt fix for either fault runs into the evidence check or into the other fault (section 5).

The two are decided together because the obvious fix for 802 ("normalize dates, else missing") is exactly what
causes 801.

## Decision

### 1. One rule for the field
"Allowed to be missing" means the **source** states no delivery timing. It does not mean the model reported none.

| Source has delivery wording (section 3) | Model's `requested_date` | Result |
|---|---|---|
| any | present, reads as a calendar date (section 2) | Order carries the ISO date. A past date is a warning (unchanged) |
| any | present, does not read as a date | Blocking REQUESTED_DATE_UNSUPPORTED; order carries no date |
| **yes** | **missing** | **Blocking REQUESTED_DATE_UNSUPPORTED (new, RC1-801)**, citing the wording |
| no | missing | Passes; the date stays absent (gate-0 rule, unchanged) |
| any | contradictory | SOURCE_CONFLICT (unchanged) |
| any | ambiguous, unreadable or unverified | Blocking (unchanged) |

**Invariant:** every model failure on this field ends in a block or a correct ISO date, never in a silently dropped
request. A model that wrongly abstains on a real date ("January 17, 2027" returned `missing`) also blocks, because
the wording is there. That is a false block, which is the safe direction and is counted in the false-block rate.

### 2. RC1-802: read written-out dates in code, not in the prompt
- A new `harbor/dates.py` holds `parse_requested_date(text) -> date | None`. It is deterministic, has no locale
  guessing, and is versioned with the ruleset (`validate-1.3`).
- It accepts only a value that is wholly a date, case-insensitive, with whitespace normalized:
  - `2027-01-17` (today's rule);
  - `January 17, 2027`, `January 17 2027`, `Jan 17, 2027`, `Jan. 17, 2027`, ordinals (`January 17th, 2027`);
  - `17 January 2027`;
  - any of these after a weekday (`Friday, January 15, 2027`). The weekday must agree with the date, or the value
    blocks.
- It rejects, and the value then blocks:
  - numeric forms other than ISO (`01/02/2027`, `1.2.27`): month and day order is a guess (Q2);
  - no year (`January 17`): the year would be inferred (Q3);
  - two-digit years, relative dates ("next Tuesday"), ranges ("Jan 15-17"), times;
  - wording around the date ("by January 17, 2027", "no later than ...") (Q4).
- The field keeps the text as written, with its evidence. The prompt, the evidence check and corrections are
  unchanged: corrections stay ISO-only, because a reviewer types a date, not a quote.
- The check records `observed` as written and `detail.date` as the ISO date, so the reviewer sees both.
- `order.requested_date` is the parsed ISO date or `null`, never text. This also fixes the raw "by end of next
  week" that R2's order carried.
- Identity compares the parsed date when there is one. Then an amendment restating "January 17, 2027" as
  "2027-01-17" is not a change of terms. This bumps `TERMS_VERSION` (Q6).

**Rejected: ask the model for ISO.**
- The evidence check would withhold "2027-01-17" against the quote "January 17, 2027" (`VALUE_NOT_IN_QUOTES`), so
  the case still blocks.
- Wording it as "ISO or missing" invites the model to drop vague dates. That is RC1-801.

**Rejected: return both the written and normalized values from the model.** It needs a schema change and more
output tokens, and the model would be doing what a few lines of deterministic code do.

### 3. RC1-801: a deterministic guard (recommended) over a prompt change
**Options:**

| | A. Deterministic guard (recommended) | B. Prompt change | C. Both |
|---|---|---|---|
| What | Code finds delivery-timing wording in the parse. If it exists and the field is `missing`, block | Tell the model to carry any stated timing as present text, never `missing` | A now, B later |
| Guarantee | Holds for any model output | Lowers the miss rate; R2's carry rate was 1 of 3 | A's |
| Exit test ("vague date, no other blocker, not approvable") | A unit test over a parsed document and a `missing` draft, no model | Needs model calls; a validator test on present text already passes today | A's |
| Evaluation | Prompt unchanged. R2 extraction figures still describe the shipped prompt | `prompt_version` bump: re-run the development eval; PRD 17.1 moves DG-117/129/132 to development | B's cost |
| Cost | No spend; a false cue costs a false block | Spend to verify; no guarantee | Both |

**Recommendation: A.** B cannot meet the exit without a model, cannot promise the fix, and costs held-out cases.
If carry rate matters later, a prompt change can be its own ticket, measured on development data.

**How the guard works (design for Phase 2):**
- **Where.** The extraction worker computes `date_cues` from the parsed document, beside the DOCUMENT_INSTRUCTION
  scan (`harbor/worker.py:245`). They are stored with the extraction result and copied into the revision payload,
  versioned `cue_version`. The validator reads them from the payload, so it stays pure and replayable (ADR 0015).
  Amendments: a revision carries the cues of every original it draws on.
- **What counts as a cue.** A segment where delivery-timing wording has stated content after it, in the same
  segment:
  - terms: deliver, delivery, delivered, need(ed) by, need(ed) on, arrive, arrival, ship by, no later than,
    requested date, due;
  - plus ASAP, rush and urgent, which are their own content.
  - The list is written from the business rule, not from held-out text. It is short on purpose, and Reid reviews
    it (Q5).
- **What does not count** (each one matches a development case; inventory section 4):
  - email header segments (`a1.h.*`);
  - forwarded or reply header lines inside a body: `Date:`, `Sent:`, `On ... wrote:` (DG-03, DG-04);
  - spreadsheet header-row cells, and any label with nothing after it, such as `Requested Date` over blank cells
    (SD-04);
  - quoted lines (`>`) do count: an earlier message in the thread is still the order's text.
- **The check.**
  - `header.requested_date`, outcome `unknown`, blocking, REQUESTED_DATE_UNSUPPORTED.
  - Message: "The document mentions delivery timing, but no requested date was read: enter the date, or record that
    none was requested."
  - Evidence is the cue's segment and quote. Source text goes only where evidence already goes, never to
    telemetry (ADR 0032).
- **Clearing it.**
  - A reviewer enters the date (`set_field requested_date`, ISO, existing).
  - Or the reviewer records "no requested date", with evidence and a reason (Q7). Without the second path, a
    "Rush delivery." order with no date could clear only by inventing a date.

### 4. Why the RC1-802 fix cannot reopen RC1-801
- The parser changes only the "present" branch, and only by turning a fully matched date into ISO.
- The guard reads the parse, not the model's status, so a model that starts abstaining on dates still blocks.
- Both ship in one PR with the full section 1 matrix as tests. RC1-801's exit is among them: a vague date, a
  `missing` field and no other blocker is not approvable.

### 5. Evaluation consequences
- **R2 stands as published.** The report and run record are not regenerated. The fix is measured only by a future
  held-out set.
- **The six date cases are exposed for this rule:** DG-101..103, 117, 129 and 132. Their phrases are in the report,
  and the guard's terms were written after reading it. Recommendation: label them exposed for the requested-date
  rule in any later reading, and leave the frozen manifest alone (Q1).
- **Development coverage.** New tests run on synthetic drafts and synthetic parsed documents, authored fresh. They
  also run the cue scanner over all 12 development fixtures, asserting no cue where the gold is `missing`
  (LF-02, SD-04, DG-01..04). The development manifest does not change (Q8).
- The scorer does not change. It already compares ISO order dates (`heldout_score.py:179`).

### 6. Phase 2 scope (after approval)
1. `harbor/dates.py` and its form table tests.
2. The cue scanner, `cue_version`, and cues carried into the revision payload. Check whether a migration is needed
   (the payload is JSON; none is expected).
3. Validation `validate-1.3`: the section 1 matrix, ISO-only `order.requested_date`, and the parsed date in
   identity terms.
4. The "no requested date" decision, if Q7 is approved (API; the screen action may split out).
5. Tests: the 801 and 802 exits, the full matrix, development fixtures with no false cues, and every frozen hash
   unchanged.

## Consequences
- Clean orders with a plainly written date stop being held. Stated but unusable timing always reaches a person.
- A cue on text that is not really a delivery request (for example, "delivery" in a signature) is a false block.
  The guard trades false blocks for zero dropped dates, and the false-block rate measures that trade.
- Revisions extracted before `cue_version` have no cues. See Q9.
- One more versioned input to validation. Reports stay reproducible from the payload alone.

## Questions (approved 2026-12-12, as recommended)
1. **Exposure:** label DG-101..103/117/129/132 as exposed for the requested-date rule (recommended), or move them to
   development under PRD 17.1? This is not a prompt change, but the guard's terms were written after reading their
   phrases.
2. **Numeric dates:** keep `01/02/2027` blocking (recommended; month and day order is a guess), or accept US
   `MM/DD/YYYY` because Harbor's customers are US? A middle option is to accept only when the day is over 12.
3. **No year:** keep "January 17" blocking (recommended), or infer the next occurrence?
4. **"by January 17, 2027":** block for a person (recommended for now; "by" and "on" read alike, but "after" does
   not), or accept a fixed set of prefixes (`by`, `on`, `no later than`) as the same date?
5. **Cue terms:** approve the list in section 3, or name changes.
6. **Identity:** compare the parsed date in duplicate and amendment terms and bump `TERMS_VERSION` (recommended)?
7. **"No requested date" decision:** add it as a reviewer decision with evidence and reason (recommended)? Should
   the screen action ship in the same story or split out?
8. **Development data:** unit-level synthetic tests and the 12 fixtures only (recommended), or grow the development
   manifest with date cases (a Gate 0 change-log entry and a re-pin)?
9. **Older revisions without cues:** validate as today and show "cues not computed" in the check detail
   (recommended), or block until re-extracted?
