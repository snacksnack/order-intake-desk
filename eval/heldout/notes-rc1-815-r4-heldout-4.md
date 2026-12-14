## The G4 verdict

R4 is `heldout-4`'s one scored run, and the last G4 attempt (ADR 0045). It covered 300 cases: 150 `po-compact` PDFs
uploaded and 150 `reply-thread` emails pasted, under the frozen config above. All 300 were recorded. Nothing failed,
was held or was retried (300 calls). Spend was $0.6293 of $4.50, over 70 minutes.

**G4 closes as not met.** On R4 (`heldout-4`, run once), blocking-exception recall was 289 of 300 (96.3%). The exact
one-sided 95% bounds are 94.0% and 97.9%, so 95% was not established: it needed at most 8 misses, and there were 11.
This was the last attempt (ADR 0045). No further held-out set will be built for G4, and no earlier set is rescored.
The independence limits are in "Independence" above and in "Conduct and disclosure" below.

**The other four targets were met again:**
- Field extraction: 7694 of 7708.
- SKU top candidate: 1231 of 1234 resolvable lines.
- SKU precision when presented as unambiguous: 1231 of 1231.
- Reference-size profile (30 cases): 30 of 30 reached review within 60 s (p95 27.78 s), and 30 of 30 cost at most
  $0.25 (max $0.004832).

The customer was resolved correctly on 300 of 300.

**Unlike R3, some orders that needed review came out approvable: 4 of them** (DG-404, DG-507, LF-449, LF-543). In
each one the only blocker was the missed one, so the customer's timing or split request would have been dropped
without a hold.

## Predictions recorded before the run, against the result

Every prediction recorded in the config came true:
- the 2 recall misses (DG-418, DG-536)
- the 5 false blocks (LF-424, DG-474, DG-499, DG-406, DG-459)
- the 4 extra UNKNOWN_UNIT blockers (DG-438, 443, 490, 538)

The 9 other misses were all in the cases the diagnostic could not predict, because it cannot see document text.

## Misses, read from the run record

| Finding | Cases | Predicted before the run? | Effect |
|---|---|---|---|
| Vague timing read as no requested date, and nothing else flagged it: A9 "Please hold until our office move is complete, then send." (PDF notes), A16 "If you can ship it in the next couple of days that would be great.", A17 "Our new hygienist starts on the 15th so we'd love these a few days before that.", A23 "Please drop it off once the Westside renovation wraps up.", A25 "Same turnaround as last time please." | LF-449, DG-425, DG-497, DG-404, DG-507 | No (not visible to the diagnostic) | 5 recall misses. LF-449, DG-404 and DG-507 came out approvable. 21 of 26 date blockers were caught |
| A split request was not held as UNSUPPORTED_TERMS: C5 "Exhibit tab dividers go to the trial team war room, 3 Granite Way; everything else to Main office." (PDF notes), C13 "Let's do 60/40, with Harbor Street getting the bigger share.", C14 "Some of this should go to Mill Road too, Dana will tell you which.", C16 "Can it go to both offices? They're each running low." | LF-543, DG-465, DG-411, DG-546 | No (not visible to the diagnostic) | 4 recall misses. DG-411 and DG-546 raised ADDRESS_UNRESOLVED instead, so they were still blocked but for the wrong reason. LF-543 came out approvable. DG-465 was held by its missing PO. 23 of 27 splits were caught |
| An ambiguous line with no unit written raised no UNKNOWN_UNIT: H5 "Legal pads: 5" | DG-418 | Yes (X3) | 1 recall miss. The case is blocked either way |
| A pack count named no product: I6 "Ballpoint pens, fine blue, 144 count: 1" raised AMBIGUOUS_PRODUCT in place of UNKNOWN_UNIT | DG-536 | Yes (X4) | 1 recall miss, plus an extra blocker. The case is blocked either way |

## False blocks and extra blockers

| Finding | Cases | Predicted? | Effect |
|---|---|---|---|
| A date written out in words was not read: "March fifteenth, two thousand twenty-seven", "April the first, 2027" | LF-424, DG-474 | Yes (X1) | 2 clean near misses held |
| A ship-to named by its street ("Mill Road, Unit B") was not matched | DG-499 | Yes (X2) | 1 clean near miss held |
| A pack count in the description ("Bottled water 24 count", "dry-erase markers, black, 12 count") matched no product | DG-459, DG-406 | Yes (X4) | 2 clean near misses held |
| A single-site PDF note that names a second place was read as an address question: D1 "Deliver entire order to Main office. Do not send to our former address at 12 Dock Street." raised ADDRESS_UNRESOLVED; D3 "...for the Kestrel Point satellite office, but our staff will carry them over. Ship everything to Main office." raised SOURCE_CONFLICT | LF-542, LF-514 | No | 2 clean near misses held |
| An informal name written with a unit drew an extra UNKNOWN_UNIT | DG-438, 443, 490, 538 | Yes (X5) | Extras on already-blocked cases |
| C15 "Please send one box of each glove size to each office." The model left three quantities ambiguous, which raised INVALID_QUANTITY on each. The split was still caught | DG-478 | No | 3 extras on a blocked case |
| The C2 split PDF ("Deliver half to 200 Wharf St and half to our records storage at 45 Pier Lane.") also raised REQUESTED_DATE_UNSUPPORTED | LF-479 | No | 1 extra on a blocked case |

Seven of the 30 near misses from the phrase list were held (LF-424, LF-514, LF-542, DG-406, DG-459, DG-474,
DG-499). No adversarial case was held.

No finding was rerun or tuned. Under ADR 0045 there is no R5. A rule or prompt change built from these cases is
ordinary development, and it cannot reopen G4.

## Conduct and disclosure

- **The freeze held.**
  - The config was frozen at code `64342b3` and committed before the first call (PR #90). The run started from
    `6f22964`, which differs only by that config.
  - At start, the runner checked the versions, the manifest hash and a clean tree.
  - The runner read no answer, and nothing changed between the run and scoring.
- **Not independent** (see "Independence" above).
  - The edge phrasings came from a separate agent, not a person.
  - The same session wrote the answers and ran and scored R4.
  - A separate agent decided the annotation pack; it was independent of that session, but not of Claude.
  - Reid has not reviewed these results independently.
- **Authoring.** No authoring defect was found. Every case passed `assert_distinct_products`, and no miss or extra
  traces to a generated repeat.
- **Not scored here:**
  - DOCUMENT_INSTRUCTION on the 9 adversarial cases (RC1-788). All 9 reached the right outcome (ready).
  - `.xlsx` and uploaded `.eml`, which are not exercised until RC1-755.
- No source content went to any span, tag, metric or log. Run records are evaluation artifacts in
  `eval/results/heldout/`, outside the application image.
