# 43. Vague timing without delivery words, and dates in ordinal words

Status: Proposed (RC1-811, 2026-12-13). Q1-Q8 decided as recommended by Reid, 2026-12-13, before the build; the term
lists in decisions 2 and 3 are the builder's and are reviewed in the story PR. Becomes Accepted in that PR. Amends ADR
0036 sections 2 and 3.

## Context
R3 (`docs/heldout-3-report.md`) found two misses and three false blocks in the requested-date rule. The
[inventory](../rc1-811-inventory.md) traces them:
- **Misses (DG-292 A6, DG-231 A7).** The model read the date `missing` and `date-cues-1` found nothing: neither line
  has a delivery word. Over the published phrases the scan misses 8 of the 10 email vague phrasings (A5-A10, A12,
  A13). R3 caught most of them only because the model carried the text.
- **False block, DG-206 (D4).** "please deliver there": the place-only exception does not know "there".
- **False blocks, DG-249 (B2) and DG-274 (B5).** "the fourteenth of January, 2027" and "June first, 2027" are written
  dates the parser refuses.

The rule (ticket, Gate 0 change log 2026-12-12): delivery timing that names no single day blocks; timing words that
are not about delivery do not; a written-out date, ordinals included, is a date.

## Decision

### 1. Q1: widen the scan in two tiers, written from the rule (`date-cues-2`)
Patching the two phrases was rejected: it leaves six published phrasings one model drop from the same miss. A prompt
change was rejected for ADR 0036's reasons (version bump, dev re-eval, no guarantee).

### 2. Strong timing: a cue on its own
In any scanned unit (the exclusions of ADR 0036 revision 2 are unchanged: message headers, "On ... wrote:", labels
with nothing after them):
- `asap`, `rush`, `urgent` (unchanged);
- `whenever`, `sometime`, `earliest convenience`, `as soon as`;
- `within N (business|working)? (days|weeks)`;
- `end of (the|this|next)? (week|month|quarter|year)`, `week of`, `first/second/last week of`;
- `next (week|month)`, `next` plus a weekday;
- `early`, `mid` or `late` plus a month name;
- a holiday word (`holiday(s)`, Christmas, Thanksgiving, New Year, or any "... Day") after `before`, `after`, `by`,
  `until`, `over` or `for`. A holiday word alone is not a cue: "Happy holidays" is a sign-off;
- a weekday or month name with request wording in the same unit: `works`, `is fine`, `would be great`, `ideally`,
  `please`, `if possible`, `need`, or "get it/them/this" (`can we get it on Tuesday`). Full names only, so "Sat" and
  "Sun" are not read; "May" and "March" count only next to a day number or a year, since both are also verbs;
- arrival phrasings with stated content after them, read like `arrive` today: `get here`, `get it/them here`,
  `get to us`, `show up`;
- the label `target date` (and `date needed`), read like `requested date` today.

`soon` is not on the list ("Talk soon"), and neither is a bare weekday ("see you Monday").

### 3. Weak timing: a cue only beside a delivery or arrival word
`today`, `tomorrow`, `this week`, `that week`, `this month`, `morning(s)`, `afternoon(s)` count only in a unit that also
holds deliver/delivery/delivered, arrive/arrival, or an arrival phrasing from decision 2. `send` and `ship` do not
anchor: "Could you send:" opens most orders. So D1 ("send everything to Harbor Street, Westside is closed for
renovation that week") is not a cue. "this time" and "last time" are not timing at all ("not Harbor Street this
time", D2).

### 4. Q5: the place-only exception
A delivery term followed only by a place stays no cue, and a place may now be `there` or `here`, after an optional
object: `deliver (it|them|this|these|everything|all of it|the order)? (to|at|there|here)`. A timing word after it
still makes a cue ("deliver here by Friday"). Fixes DG-206 and the untried "deliver it to ..." form.

### 5. Q2: the model-note backstop (`validate-1.7`)
When `requested_date` is `missing`, no reviewer decided it, and the field's note quotes text ('...' or "...") that the
`date-cues-2` reader treats as timing, the check blocks (outcome `unknown`, REQUESTED_DATE_UNSUPPORTED). The message
says the extraction noted timing but read no date. There is no segment to cite, so `detail.model_note` carries the
note. Only quoted fragments are read, so a note like "No delivery date is specified" cannot block. It is a second tier
behind the scan: it depends on the model and is not the fix. It runs in the validator over the payload, so it also
reaches revisions extracted under `date-cues-1` or before cues, when they are revalidated.

### 6. Q3 and Q4: what still blocks, and the ordinal forms
- **Q3.** "whenever your truck is next out our way is fine" blocks. It is the customer's timing; a reviewer records
  "no requested date" in one action (RC1-805).
- **Q4.** `read_requested_date` also accepts:
  - `June first, 2027`: a month with a spelled ordinal, 1st to 31st, compounds hyphenated or spaced
    (`twenty-first`, `twenty first`);
  - `[the] fourteenth of January[,] 2027` and `[the] 14th of January 2027`;
  - either after a weekday that agrees with the date (unchanged rule).
  "the" is allowed only as the article of a day-first form. Spelled cardinals ("June one, 2027"), dates without a
  year and "on the ..." still refuse (ADR 0036 Q3 and Q4 stand).
- **Identity:** ordinal dates now parse, and identity compares the parsed date, so `TERMS_VERSION` becomes `terms-4`.

### 7. Q7: proof of no new false block
- The 12 development fixtures, as today.
- A fresh synthetic negative set written from the rule, not from held-out text: office hours, closures, greetings and
  sign-offs ("Happy holidays", "see you Monday", "Talk soon"), past-tense lines ("we ordered last week"), signatures
  with hours ("Mon-Fri 8-5"), payment terms. Every one must have no cue.
- The ticket's five phrasings, verbatim, as deterministic tests: A6 and A7 block on a `missing` draft with no other
  blocker; D4 has no cue; B2 and B5 read as their ISO dates and the order is approvable.

### 8. Q6: replay and exposure
- **Replay.** All 40 heldout-3 clean cases are re-parsed from canonical source and revalidated under `date-cues-2` and
  `validate-1.7` against R3's recorded drafts. No model call. The 13 clean near misses (inventory section 3) must stay
  clean. A false cue on any of the other 27 is reported and fixed by a rule change, never by tuning to that text. The
  vague-date cases (A1-A14) are replayed too, to report which would now be caught if the model dropped the text.
- **Exposure, in the Gate 0 change log:** the cases built from A1-A14, B1-B6 and D1-D4, and all 40 clean cases, are
  exposed for the requested-date rule. heldout-3 is not rescored; the R3 report and run record stand. G4 still needs a
  fresh held-out run.

## Consequences
- More vague email timing reaches a person even when the model drops it. Some clean emails with timing words near
  delivery will be held; a reviewer clears them with "Record no requested date". That is ADR 0036's chosen direction,
  and the false-block rate measures it.
- The lists are longer and still finite. Timing written in words neither tier knows ("once the new chair is in")
  passes when the model drops it. The note backstop narrows that, without a guarantee.
- Cues are computed at extraction, so revisions extracted before `date-cues-2` keep their old cues, including
  DG-206's false one. The ordinal reading and the note backstop reach them on revalidation; the wider scan and the
  place-only fix do not.
- Versions: `date-cues-2`, `validate-1.7`, `terms-4`. Web fixtures regenerate. The prompt, schema, document parser
  and every frozen manifest are unchanged; no model is called.
