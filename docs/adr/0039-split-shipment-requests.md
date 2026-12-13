# 39. Split-shipment requests are unsupported, not an address question

Status: Accepted (RC1-803; Q1-Q5 decided as recommended, deferred to the builder by Reid, 2026-12-12).
Amended by ADR 0042 (RC1-810, 2026-12-13): cues now have a strength, and a strong cue raises a split without two
cited candidates; Q3 below holds only for weak cues. Cue wording is `ship-cues-2`.
Implemented in `harbor/shipping.py` (`ship-cues-1`), `harbor/validation.py` (`validate-1.5`),
`harbor/corrections.py` (`confirm_single_delivery`), `harbor/revisions.py` and `harbor/worker.py`; tests in
`tests/test_split_shipments.py`. Exposure of DG-140 is recorded in the Gate 0 change log.

Implementation settled:
- **The action** is a correction kind, `confirm_single_delivery` `{address_id, reason, evidence}`. It is an address
  choice that carries `single_delivery: true`, so it and `select_address` cannot share a batch, and a later plain
  `select_address` replaces it (the split blocks again). Ship-to stays selection-only: no `set_field` on it.
- **The blocker** is UNSUPPORTED_TERMS under rule `header.ship_to`, so exception history tracks it with the same
  inputs as the address rules it replaces. Once confirmed, warning `header.ship_to_split` keeps the split visible.
- **Cue wording** (`ship-cues-1`): half, halves, split, splitting, rest, remainder, partial, partially, "part of",
  or two "N ... to" phrases in one unit ("10 boxes to Westside and 5 boxes to Harbor Street"), read in the same units
  as the date cues (`harbor.dates.cue_units`).
- **R2's DG-140 replayed** from its stored draft (no model call, the cue built from its own evidence quote "send half
  to Westside"): ADDRESS_UNRESOLVED becomes blocking UNSUPPORTED_TERMS.
- **The review screen** offers no remedy for UNSUPPORTED_TERMS yet (`permitted.json` unchanged); the button is a
  follow-up story (Q5).

## Context
R2 (`docs/heldout-2-report.md`, RC1-800) DG-140: the email says "send half to Westside, half to Harbor Street".
From the R2 run record, the model returned `ship_to` **ambiguous** with both sites as candidates, and noted "a single
ship-to cannot be stated". The gold expects **contradictory**. So ADDRESS_UNRESOLVED fired instead of
SOURCE_CONFLICT. The ticket asks which of the two a split is.

The PRD answers a different question. Section 3: "Partial fulfillment, substitutions, backorders, **split
shipments** ... are deferred. A request requiring one of these capabilities is identified as unsupported and cannot
be silently simplified to fit the implementation." Its exception table gives that case UNSUPPORTED_TERMS: "a
required out-of-scope process; reject or obtain a supported revised request."

What the app does today (`harbor/validation.py`, ship-to check):
- **Ambiguous** (R2's reading): ADDRESS_UNRESOLVED. A reviewer's address selection clears it and **leaves no
  trace on the report**. The order is approvable with everything going to one site.
- **Contradictory** (the gold's reading): SOURCE_CONFLICT. A selection clears it too, leaving a warning that the
  sources gave different addresses. Also approvable, everything to one site.

Either way, a split request becomes a one-address order through an ordinary selection. That is the simplification
the PRD rules out. So the ticket's framing, "taxonomy, not safety", undersells it. DG-140 was held in R2, but only
until a reviewer picked an address.

Neither status describes a split. Ambiguous means one value with several readings; contradictory means stated
values that conflict. A split states two values that both apply. The extraction schema has no status for that.

None of the 15 development cases has a split request, so any rule is built from DG-140 alone.

## Decision (proposed)
1. **A split-shipment request raises UNSUPPORTED_TERMS (blocking),** with detail `{"reason": "split_shipment"}`
   and the cue's evidence. That replaces ADDRESS_UNRESOLVED or SOURCE_CONFLICT as the reason the case is held.
2. **Detection is deterministic, in code, from the parse** (`ship-cues-1`), not a prompt change. It follows ADR
   0036's `date-cues-1`: read only the parsed document, never the model's output; computed once by the worker,
   stored in the revision payload, carried to later revisions; versioned. The rule fires when **both** hold:
   - `ship_to` is ambiguous or contradictory with two or more candidates, **and**
   - a segment cited by those candidates also contains a division cue: "half", "split", "part", "some ... rest",
     "remainder", or a quantity per site ("10 to Westside, 5 to Harbor Street").
   Requiring both keeps false positives low: two candidates alone is an ordinary address question.
3. **An address selection does not clear it.** It clears only through what the PRD names:
   - a **supported revised request**: a `ship_to` correction recording one delivery site, with evidence (a quoted
     later message, or a reviewer note of the customer's confirmation), or an accepted amendment; or
   - **rejecting** the case (ADR 0023).
   Once cleared, the original split stays visible on the report as a warning, as a cleared conflict does now.
4. **No prompt, schema, gold or scorer change.** The gold's "contradictory" for DG-140 stays (held-out gold is
   closed). The model's "ambiguous" is no worse a fit; both trigger decision 2.
5. **Versions.** `RULESET_VERSION` `validate-1.4` to `validate-1.5`, with the usual "Revalidate, then approve".
   The resolver is unchanged. Cues are new in the payload: a revision written before this has none, and is read
   as `cues: not_computed` (no split blocker), as ADR 0036 Q9 did for dates.
6. **Exposure.** DG-140 is exposed for this rule (the rule is written from its published phrase). Recorded in the
   Gate 0 change log; the manifest stays frozen.

## Consequences
- A split request can no longer become a one-address order by an ordinary pick.
- The R2 recall figure does not move: DG-140 is exposed, and recall is re-established only on a fresh held-out run.
- A split stated with no ship-to candidates (say, the model reported one site as present) is missed. Q3 is the
  wider alternative.
- The cue list is small and English. It is a guard for the stated case, not a general understanding of delivery
  instructions.

## Questions (decided as recommended)
- **Q1. Split = unsupported (decision 1).** Recommended: yes, per PRD section 3. The alternative is picking one of
  the ticket's two codes, which keeps the one-pick approval path.
- **Q2. Detect in code (decision 2), not by prompt.** Recommended: code. A prompt change resets the prompt version,
  needs a dev re-run with model spend, and moves DG-140 to development with a held-out replacement (PRD 17.1).
- **Q3. Both conditions, or the cue alone?** Recommended: both. Cue alone would also catch a split the model read
  as one site, at the cost of false positives on wording like "half the boxes are for the front desk".
- **Q4. What clears it (decision 3).** Recommended: a `ship_to` correction or an accepted amendment, or rejection.
  Not a selection. This adds one rule to the correction path: a `ship_to` correction is allowed on a split case.
  Today ship-to is selection-only ("FIELD_NOT_CORRECTABLE"), so this needs a narrow exception, or a dedicated
  "record single delivery" action like RC1-805's "record no requested date". Recommended: the dedicated action, so
  ship-to stays selection-only everywhere else.
- **Q5. Ticket scope.** Recommended: RC1-803 builds decisions 1-6 including the API action; the review-screen
  button is a follow-up story, as RC1-805 was for dates.
