# RC1-811 inventory: vague timing read as missing, and date false blocks (R3 findings)

Phase 1, 2026-12-13. Read: the ticket, `eval/heldout/notes-rc1-809-r3-heldout-3.md`, ADR 0036, `harbor/dates.py`,
`harbor/validation.py` (`_requested_date`), the Gate 0 change log, and the R3 run record
(`eval/results/heldout/run-rc1-809-r3-heldout-3.json`) and canonical source for DG-292, DG-231, DG-206, DG-249 and
DG-274. The current scan (`date-cues-1`) was run over the A, B and D phrases already published in
`eval/heldout/phrases-heldout-3.md`. No code changed. Design and decisions: ADR 0043.

## 1. What R3 recorded for the five cases

| Case | Phrase | Model's `requested_date` | `date-cues-1` | Outcome |
|---|---|---|---|---|
| DG-292 (A6) | "Any chance this can get here before the holidays?" | `missing`, note: "Only 'before the holidays' is stated, which is not a date." | 0 cues | Check passed: recall miss (held by SOURCE_CONFLICT) |
| DG-231 (A7) | "Just whenever your truck is next out our way is fine." | `missing`, no note | 0 cues | Check passed: recall miss (held by INSUFFICIENT_STOCK) |
| DG-206 (D4) | "Westside placed the order but Harbor Street is receiving it, please deliver there." | `missing` | 1 cue, this line | False block on a clean order |
| DG-249 (B2) | "Please deliver on the fourteenth of January, 2027." | `present`, "the fourteenth of January, 2027" | n/a | Refused by the parser: false block |
| DG-274 (B5) | "Target date is June first, 2027." | `present`, "June first, 2027" | n/a | Refused by the parser: false block |

The ticket's description quoted D1 ("Westside is closed for renovation that week") for DG-206. DG-206 is D4, as
RC1-810 already corrected in the R3 report; the ticket is corrected too. D1 is DG-260, clean in R3.

## 2. Causes, from the code

1. **Spelled ordinals.** `read_requested_date` reads numeric ordinals ("January 17th, 2027") but not words ("June
   first", "the fourteenth of January"), not the "X of Month" form, and not a leading "the".
2. **DG-206.** A delivery term is a cue unless what follows is place-only, and `_PLACE_ONLY` knows only `to`, `at` and
   `address`. "deliver there" therefore fires. So would "deliver it to Harbor Street": any word between the verb and
   "to" defeats the exception. No case carries that yet; it is the same class.
3. **The two misses are a symptom.** Of the 12 vague dates R3 caught, the scan caught 2 (DG-226 A11, DG-279 A14).
   The model carried the text on 9 (`present`, refused) and read one `ambiguous` (DG-297 A10). Over the published
   phrases, `date-cues-1` finds:

   | Fires | Does not fire |
   |---|---|
   | A1-A4 (PDF "Delivery" labels), A11, A14; B2, B3, B4; D4 | A5, A6, A7, A8, A9, A10, A12, A13; B1, B5, B6; D1-D3 |

   In email, ADR 0036's invariant (every model failure ends in a block or a correct date) holds only when the customer
   uses the scan's vocabulary. Patching A6 and A7 alone would leave six vague phrasings one model drop from the same
   miss. B5 shows a label gap: "Target date is ..." is no cue, so a dropped date there would pass too.
4. **The trap.** D1 (DG-260, clean) says "Westside is closed for renovation that week". A plain list of timing words
   ("week", weekdays, "next") would false-block it, and D2 (DG-271) says "not Harbor Street this time" beside
   "Deliver". These are the ticket's "timing words that are not about delivery".

## 3. Cases this rule touches

- **Must stay clean (13 near misses R3 left clean):** written dates LF-224, LF-226, LF-245, DG-228 (B4), DG-241 (B1),
  DG-265 (B3), DG-282 (B6); past dates LF-231, LF-246, LF-257; single-site DG-260 (D1), DG-271 (D2), DG-254 (D3).
- **Other ready cases:** 33 more of the 46 with gold outcome `ready` (clean cases, the 4 held near misses and the
  ready reference-size PDFs). The clean emails all have a `missing` date, so a wider scan could false-block any of
  them. Replayed per ADR 0043 decision 8; result in `docs/rc1-811-replay.md`.
- **Already exposed:** DG-206 for the split rule (RC1-810). This ticket adds the date rule.

## 4. Development data

The dev set has 12 fixtures, 4 of them email; `test_development_fixtures_have_cues_only_where_a_date_is_stated`
covers them. Nearly any wording list passes it, so the ticket's "no new false block on the dev set" exit is backed by a
fresh synthetic negative set as well (ADR 0043 decision 7).

## 5. Where the change lands

- `harbor/dates.py`: ordinal reading; `date-cues-2` with strong and weak timing, the place-only fix and "target date".
- `harbor/validation.py`: `validate-1.7`, the model-note backstop.
- `harbor/identity.py`: `terms-4` (identity compares the parsed date, and ordinal dates start parsing).
- Cues are computed at extraction and stored with the revision. Existing revisions keep `date-cues-1`; revalidation
  cannot re-scan an immutable revision (ADR 0036 revision 2), so only the parser and the note backstop reach them.
- Web fixtures regenerate on the ruleset bump (`gen_web_fixtures`).
