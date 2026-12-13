# 42. A split stated without halves or counts is still a split

Status: Accepted (RC1-810, 2026-12-13; Q1-Q6 decided as recommended by Reid before the build). Amends ADR 0039's
Q3 and its cue wording. Implemented in `harbor/shipping.py` (`ship-cues-2`) and `harbor/validation.py`
(`validate-1.6`); tests in `tests/test_split_shipments.py`. Exposure is recorded in the Gate 0 change log.

## Context
R3 (`docs/heldout-3-report.md`) missed UNSUPPORTED_TERMS on 4 of 8 email split requests. All 4 were held by
ADDRESS_UNRESOLVED instead, which an address pick clears, so the customer's split would be dropped. The R3 record
shows two separate causes:

| Case | Phrase | Model's ship-to | `ship-cues-1` cue | Cause |
|---|---|---|---|---|
| DG-217 (C6) | "Toner goes to Westside, everything else to Harbor Street." | ambiguous, 2 candidates on the line | none | wording |
| DG-230 (C5) | "Split it between both offices however makes sense." | missing | yes | needs 2 candidates |
| DG-278 (C8) | "Drop most of it at Harbor Street but leave a case of paper at Unit B on the way." | ambiguous, 2 candidates on the line | none | wording |
| DG-284 (C7) | "Please divide evenly, each office needs its own stock." | missing | none | both |

ADR 0039 required both a cue and two or more cited candidates (its Q3), to keep false positives low. The cost of
that choice is now measured: a split stated without naming the sites, or one the model reads as missing, is not
caught.

Loosening Q3 is not free. 46 of R3's 100 `po-compact` PDFs carry a `ship-cues-1` cue from the terms boilerplate
"Partial deliveries are accepted only with the requisitioner's written consent." It is harmless today because ship-to
is present on all of them. If a cue alone could raise a split, any of those POs whose ship-to came back missing
would be held on the wrong reason.

## Decision
1. **Cues have a strength.** `ship-cues-2` stores `strength` on each cue.
   - **Strong**: split, splitting, divide, divided, dividing, evenly, "each office/site/location". These words state
     a division on their own.
   - **Weak**: half, halves, rest, remainder, partial, partially, "part of", "everything else", "most of it/them",
     and two "N ... to" phrases in one unit. These can also be a quantity ("half a case"), a terms clause ("Partial
     deliveries...") or ordinary prose ("the rest of the gloves next month").
2. **The rule** (`split_request`) never fires when ship-to was read as one present site. Otherwise:
   - a **strong** cue anywhere in the document raises the split;
   - a **weak** cue raises it only in a segment cited by two or more ambiguous or contradictory candidates (ADR
     0039's rule, unchanged).
   When fewer than two candidates were read, the blocker names no sites ("across more than one site") and
   `detail.sites` is empty.
3. **What clears it is unchanged** (ADR 0039 decision 3): `confirm_single_delivery` with evidence, or rejection. An
   address pick does not.
4. **Parse only.** The rule still reads the parsed document and the model's ship-to status and candidates, never the
   model's free-text note. The notes on DG-217 and DG-278 said "splits delivery"; they are not used.
5. **Versions.** `ship-cues-1` becomes `ship-cues-2`, and `validate-1.5` becomes `validate-1.6`, with the usual
   "Revalidate, then approve". Stored cues are not recomputed. A `ship-cues-1` cue has no `strength`; the rule reads
   it from the cue's stored quote with the `ship-cues-2` word lists, so a case extracted before this change with
   "Split it between both offices" and a missing ship-to is held on revalidation too.
6. **Exposure.** The rule was written from R3's published phrases, so DG-217, 230, 278 and 284 are exposed for the
   split rule. The 4 caught splits (DG-253, DG-281, LF-262, LF-269) and the 4 single-site near misses D1-D4 (DG-260,
   DG-271, DG-254, DG-206) were replayed against it and are tested verbatim, so they are exposed too. heldout-3 is not
   rescored, and G4 still needs a fresh held-out run (ADR 0040, ADR 0041 decision 4).

## Evidence (local replay, no model call)
The 12 exposed cases' stored R3 drafts, with cues recomputed from their sources under `ship-cues-2` and validated
under `validate-1.6`:
- DG-217, 230, 278 and 284: ADDRESS_UNRESOLVED becomes UNSUPPORTED_TERMS. No other blocker changes.
- DG-253, DG-281, LF-262, LF-269: still UNSUPPORTED_TERMS.
- D1-D4: no ship-cue; no split. DG-206 (D4) is still held by REQUESTED_DATE_UNSUPPORTED, a date-cue finding that
  belongs to RC1-811, not this rule.

False positives were checked against synthetic near misses (the tests) and the source documents under
`fixtures/{DG,LF,SD}-01..05`: no cue of either strength in any of the 14 that parse (SD-03 is rejected at parse by
design). That set includes R1's three held-out cases (DG-05, LF-05, SD-05), whose one run is closed; only their source
text was scanned, no gold was opened, and nothing was found. The other 188 heldout-3 texts were not scanned, because
scanning them would expose them too.

## Consequences
- A split stated in strong words is held whatever the model read, unless the model read one present site.
- A split stated only in weak words still needs the model to read two or more sites on that line.
- A split the model read as one present site is still missed. Catching it means letting a cue override a present
  ship-to, which ADR 0039 Q3 and this ADR's Q2 both decline.
- "half" moved from the recommended strong list to weak while building. It was not needed for any R3 miss, and
  "half a case" is a quantity; making it strong would hold any such order whose ship-to came back missing on the
  wrong reason. Half-and-half splits with two named sites (DG-253, LF-269) are still caught through the weak path.
- The word lists are small and English. They guard the stated cases, not delivery instructions in general.

## Questions (decided as recommended)
- **Q1. New wording.** divide/divided/dividing, evenly, "each office/site/location" (strong); "everything else",
  "most of it/them" (weak). No general "two destinations" pattern: it would come close to D2.
- **Q2. A cue without candidates.** Two tiers: strong cues fire without candidates when ship-to is not one present
  site; weak cues keep ADR 0039's rule.
- **Q3. The model's note.** Not used; the rule stays parse-only.
- **Q4. Exposure.** All 12 cases in the Gate 0 entry; tests use the published phrases on synthetic documents; no
  scan of the other heldout-3 texts.
- **Q5. Versions and ADR.** `ship-cues-2`, `validate-1.6`, no backfill; this ADR, Accepted in the build PR.
- **Q6. Report correction.** The R3 report's DG-206 row quoted D1; DG-206 is D4. Corrected in the R3 notes and the
  report regenerated (no count changes), with a dated note.
