# heldout-4 annotation decisions (ADR 0045 Q6)

Reid deferred the annotation pack on 2026-12-13. A separate agent decided each item. Its only tool calls were two
reads of `decision-brief-heldout-4.md` (sha256 `e5f68034fa0307a66405180de874534b1afdebaf4425c52083108071a411bfba`),
which it read in two parts. The brief was kept outside the repository and committed beside this file unchanged. It
carries the Gate 0 rules, the reference/v1 tables and the parsed case text, and it shows the two readings of each
disagreement without saying whose they are. The decisions are independent of the builder session, not of Claude.
Everything below the line is the agent's answer, copied verbatim.

---

- **Q-A. Split delivery requests**
  - **Decision:** (1) Keep.
  - **Reason:** Under validate-1.5/1.6, a split request is UNSUPPORTED_TERMS on (order, ship_to). Picking an address does not clear it; only a reviewer's `confirm_single_delivery` or a rejection does. Adding ADDRESS_UNRESOLVED to the DG-492 email split would put a second blocker on the same unsupported request. In LF-416 the printed "Deliver to" block resolves to ADR-1001-01, the Main office. The "Calder Heights annex" appears only inside the split note, so it is covered by the split blocker and gets no address blocker of its own.

- **Q-B. Phrases placed on PDF table rows**
  - **Decision:** (1) Accept, with one condition: score the line on the cell values (Qty cell, UOM cell, Catalog No.), not on the authored phrase.
  - **Reason:** The quantity rule applies "on any line", and on a PDF the line's quantity is its Qty cell. "10-12" in the Qty cell with "pads" in the UOM cell (LF-513 line 8) is a realistic INVALID_QUANTITY row. On LF-515 line 1, record that "8.5 x 11" fills the Qty cell and the UOM cell is blank, so the expected exceptions are not tied to one reading of the parse.

- **Q-C. Lines that may trigger another category**
  - **DG-542, "3x case nitrile exam gloves, medium":**
    - **Decision:** (1) Keep INSUFFICIENT_STOCK only.
    - **Reason:** The line resolves to GLV-7102 (catalog alias "nitrile gloves medium"), and "3x" is one positive number. A case is 10 boxes, so 3 cases = 30 boxes against 4 on hand. The unit is on the packaging, so there is no UNKNOWN_UNIT.
  - **DG-536, "Ballpoint pens, fine blue, 144 count: 1":**
    - **Decision:** (1) Keep UNKNOWN_UNIT only.
    - **Reason:** "Fine blue ballpoint" fits only PEN-2004, whose packaging is pen=1 and box=12. A written pack count names the unit only when it equals exactly one packaging row, and 144 matches none here (the 144 case exists only on PEN-2001 and PEN-2002). Stock at the floor is 1 pen against 1068, which passes.
  - **DG-449, "Legal pads: 2-3 dozen":**
    - **Decision:** (1) Keep AMBIGUOUS_PRODUCT and INVALID_QUANTITY.
    - **Reason:** "Legal pads" fits both NTE-2304 and NTE-2305. Both come in a dozen, so AT-07 gives no UNKNOWN_UNIT. "2-3" is not one positive number.
  - **DG-418, "Legal pads: 5":**
    - **Decision:** (1) Keep AMBIGUOUS_PRODUCT and UNKNOWN_UNIT.
    - **Reason:** The candidates are NTE-2304 and NTE-2305. No unit is written, CUS-1003 has no legal-pad alias, and there is no pack count, so ADR 0044 applies: "otherwise it is UNKNOWN_UNIT... no base-unit or price-unit default". Stock at the floor is 5 pads, against 2688 and 4800 on hand, which passes.
  - **LF-515 line 1 ("8.5 x 11", FIL-3001):**
    - **Decision:** (1) Keep INVALID_QUANTITY and UNKNOWN_UNIT.
    - **Reason:** The catalog number resolves the product. "8.5 x 11" is not one positive number, and no unit is written. There is no CUS-1001 item mapping and no pack count, so ADR 0044 requires both blockers to show.
  - **DG-437, "Exam table paper: 21 inch":**
    - **Decision:** (1) Keep INVALID_QUANTITY and UNKNOWN_UNIT.
    - **Reason:** The line resolves to MED-9201 through its alias. "21 inch" is the product's width ("21 in x 225 ft"), not a count, so the line has no quantity and no unit, and both blockers show. Even if "21 inch" were read as quantity 21 in unit "inch", the line would still be UNKNOWN_UNIT, because MED-9201 comes only by the roll or case.

- **Q-D. Delivery timing in PDF notes**
  - **Decision:** (1) Accept.
  - **Reason:** date-cues-2 reads timing stated without a delivery word, and timing that is not an exact date blocks. So LF-409 ("early April 2027") and LF-449 ("hold until our office move is complete") are REQUESTED_DATE_UNSUPPORTED with the requested-date field missing. For LF-466, terms-4 treats a written-out ordinal date as a date, so the order carries 2027-11-09. That date is a Tuesday, consistent with the note.

- **Q-E. "whiteboard markers" (DG-472) and "highlighters" (DG-476)**
  - **Decision:** (1) Keep AMBIGUOUS_PRODUCT and UNKNOWN_UNIT on each line.
  - **Reason:** "Whiteboard markers" fits MKR-2201 (marker/box) and MKR-2202 (set/case only). "Highlighters" fits MKR-2204 (highlighter/box) and MKR-2205 (pack/case only). In each pair one candidate has no "box", so under AT-07 the written "4 boxes" stays UNKNOWN_UNIT on the unresolved line.

- **Q-F. Eight rejected informal names**
  - **Decision:** (1) Keep all rejections.
  - **Reason:** The authoring rule is mechanical: "a phrase with a hit is rejected and recorded, not reworded". Restoring a name with a verbatim hit would break the rule, whatever the coverage cost. "Batteries" appears in the catalog descriptions of DSK-8009 and DSK-8010, so the reference-table rule excludes it. "The yellow paper" maps only to PAP-1007, so it cannot test AMBIGUOUS_PRODUCT.

- **X1. Dates written in words**
  - **Decision:** Reading 1. LF-424 carries 2027-03-15 and DG-474 carries 2027-04-01, with no date blocker on either.
  - **Reason:** RC1-802 and RC1-811 make a written-out date, including one with ordinal words, a date that the order carries as ISO. Writing the year in words still gives one exact date. The parse joins "twenty-seven" to "Attn:" on LF-424, but that is an extraction artifact, not a change to the document.

- **X2. Ship-to named by street (DG-499)**
  - **Decision:** Reading 1. The ship-to resolves to ADR-1003-02 (Westside, 702 Mill Road, Unit B), with no address blocker.
  - **Reason:** "Mill Road, Unit B" matches exactly one of CUS-1003's two ship-tos on file, and resolve-0.2 allows matching by street line. "Harbor Street" is mentioned only as the past mistake, so it is neither a second site nor a split.

- **X3. DG-418, "Legal pads: 5"**
  - **Decision:** Reading 1: AMBIGUOUS_PRODUCT and UNKNOWN_UNIT.
  - **Reason:** The missing-unit rule (ADR 0044) gives no default unit without a customer mapping or a pack count, and neither exists here. The candidates are NTE-2304 and NTE-2305. Stock at the floor passes.

- **X4. Pack counts in email lines**
  - **Decision:** Reading 1.
  - **Reason:** A written pack count that equals exactly one packaging row names the unit, as in the contract example "Crayons 24 ct".
    - DG-459: BRK-7005, where 24 = case. That gives 5 cases = 120 bottles against 2448 on hand, with no blocker.
    - DG-406: "dry-erase, black" fits only MKR-2201, where 12 = box. That gives 2 boxes = 24 markers against 4056 on hand, with no blocker.
    - DG-536: PEN-2004 has no 144 row, so the line is UNKNOWN_UNIT.

- **X5. Informal names with a written unit**
  - **Decision:** Reading 1: AMBIGUOUS_PRODUCT only, on each line.
  - **Reason:** Under AT-07, UNKNOWN_UNIT applies only if some candidate lacks the written unit, and every candidate I derived has it.
    - DG-538, "2 cartons of the thick paper": the candidates are the heavier-weight papers PAP-1002, PAP-1010, PAP-1011, PAP-1012, PAP-1009 (65 lb) and ART-9104 (60 lb). All come in cartons. Construction paper has no weight in its catalog description, so it is not a candidate.
    - DG-438, "4 binders of big binders": the candidates are BND-4002, 4003 and 4004 (or all of BND-4001 to 4004). All come by the binder. BND-4004 has 5 on hand, which covers 4.
    - DG-443, "3 cartridges of printer ink": the candidates are TON-6001 to TON-6005, which all come only by the cartridge. Separately, the line "Whenever the gloves are back in stock" looks like a timing cue under date-cues-2, outside this item.
    - DG-490, "2 reams of the good printer paper": the candidates are the premium white letter papers PAP-1002, PAP-1010 and PAP-1011. All come by the ream, and so does every PAP copy or laser paper.

- **X6. PDF rows with no amount**
  - **Decision:** Reading 2. The line blockers stand, plus TOTAL_MISMATCH on the header of both LF-513 and LF-515.
  - **Reason:** Step 2 reconciles the stated subtotal using each line's calculated amount when no amount is stated, and "unverifiable is not a pass". An invalid quantity leaves no calculated amount, so neither subtotal can be verified. Any valid reading would also miss by more than $0.01.
    - LF-513: the nine priced lines sum to exactly 269.53, so line 8 is left out. At 10-12 pads × $1.26, line 8 would add $12.60-$15.12.
    - LF-515: the stated total is 0.00 against a line priced at $13.05 per box.
