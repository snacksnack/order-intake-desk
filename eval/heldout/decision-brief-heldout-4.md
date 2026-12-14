# Decision brief: heldout-4 annotation items

You are deciding annotation questions for a synthetic order-intake test set. A distributor (Harbor Office Supply) receives purchase orders as PDFs (a law firm) and emails (a dental group). Each case's expected answer is a set of blocking exceptions. Decide each item below **from the business rules and the case text in this brief alone**. Use no tools, and do not look anything up: everything you may rely on is below. Exception codes: AMBIGUOUS_PRODUCT, PRICE_MISMATCH, TOTAL_MISMATCH, SOURCE_CONFLICT, PO_MISSING_OR_COLLISION, UNKNOWN_UNIT, INSUFFICIENT_STOCK, ADDRESS_UNRESOLVED, UNSUPPORTED_TERMS, INVALID_QUANTITY, REQUESTED_DATE_UNSUPPORTED.

## Business rules (Gate 0, section 2, as amended)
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

### Amendments from the change log
- 2026-12-09: validation `validate-1.0` (RC1-744, ADR 0015). No rule in this document changed. Two readings were
  made explicit: a quote is per order unit unless only the price-unit reading reconciles the stated amount or
  equals the customer's price (recorded on every check), and a past requested date is a warning, not a block.
  Freshness is enforced at approval against live ERP facts (RC1-759, RC1-747); snapshot facts are never fresh.
  Resolver `resolve-0.2` also matches a ship-to by street line and postal code.
- 2026-12-12: validation `validate-1.3` and identity `terms-3` (RC1-801, RC1-802, ADR 0036). Section 2's "a missing
  requested date is allowed and stays absent" now reads: allowed when the document states no delivery timing
  (a deterministic scan of the parse, `date-cues-1`), or when a reviewer records that none was requested. A
  written-out date ("January 17, 2027") is a date, and the order carries it as ISO. The prompt, schema, parser and
- 2026-12-12: validation `validate-1.5` and split cues `ship-cues-1` (RC1-803, ADR 0039). A request to split
  delivery across sites is unsupported (PRD section 3): it raises UNSUPPORTED_TERMS, which an address selection does
  not clear; a reviewer's `confirm_single_delivery` with evidence, or rejection, does. The prompt, schema, parser,
  gold and every frozen manifest are unchanged; no model was called. **Exposure:** DG-140 is exposed for the split
  rule, because it was written from its phrase published in R2's report. Any later reading of `heldout-2` reports it
  apart for that rule. The manifest stays frozen.
- 2026-12-13: validation `validate-1.6` and split cues `ship-cues-2` (RC1-810, ADR 0042). A split stated without
  halves or counts is still a split: strong wording ("split it between both offices", "divide evenly") raises
  UNSUPPORTED_TERMS whenever ship-to was not read as one present site, and weak wording ("everything else", "most of
  it") still needs two or more cited sites. An address pick still does not clear it. The prompt, schema, parser,
  gold and every frozen manifest are unchanged; no model was called. **Exposure:** DG-217, 230, 278 and 284 are
  exposed for the split rule, because it was written from their phrases published in R3's report. DG-253, 281,
- 2026-12-13: validation `validate-1.7`, date cues `date-cues-2` and identity `terms-4` (RC1-811, ADR 0043). Section
  2's missing-date rule now also reads timing stated without a delivery word ("whenever your truck is next out",
  "before the holidays", "Thursday or Friday, either one works"), with weak wording ("that week", "tomorrow") counted
  only beside a delivery word; "deliver there" is place-only; a `missing` date whose model note quotes timing blocks.
  A written-out date with ordinal words ("June first, 2027", "the fourteenth of January, 2027") is a date. The prompt,
- 2026-12-13: resolver `resolve-0.4` and validation `validate-1.8` (RC1-812, ADR 0044). Section 2 gains the missing-unit
  rule: a written pack count names the unit, nothing else defaults it; the quantity is checked before the unit and
  without a product; both blockers show; a missing unit's floor can fail stock. AT-07 is unchanged, so an informal
  name with a unit some candidate lacks still raises UNKNOWN_UNIT. The prompt, schema, parser, gold and every frozen
  manifest are unchanged; no model was called. **Exposure:** the rule was written from R3's report and records, and

Additional rule (PRD 3.1, AT-07): an informal product name that fits more than one catalog product is AMBIGUOUS_PRODUCT on the line; on that unresolved line, a written unit that some candidate does not come in stays UNKNOWN_UNIT.

## The items to decide

For each item, give: **Decision** (one of the options, or your own exact answer), and a **Reason** of one to three sentences that cites the rule. Exception codes are scored as (code, line, field). Where an item names a line, say which exceptions that line (and the order header, if any) should carry. Two readings are shown for most items; they are unattributed, and neither is presumed right. You may choose neither.

### Q-A. Split delivery requests (LF-416 notes line; DG-492 "2 cases of gloves to Westside and the other 3 to Harbor Street")
Current annotation: a split request is UNSUPPORTED_TERMS on (order, ship_to). In an email split, no ship-to is selected and there is no ADDRESS_UNRESOLVED. In a PDF split, the ship-to is the printed "Deliver to" block (the Main office). The previous held-out set used the same reading.
Options: (1) keep this reading; (2) change it (say exactly how).

### Q-B. Phrases placed on PDF table rows
A PO line is a table row, so a phrase like "Legal pads - 10-12 pads" appears on the PDF as cells: quantity "10-12 pads", item "Legal pads" (LF-513 line 8), or quantity "8.5 x 11", item "Manila folders, letter" (LF-515 line 1). The phrase as written is not one string in the document.
Options: (1) accept phrases split across cells; (2) keep such phrases out of PDFs (email only).

### Q-C. Lines whose phrase was written for one category but may trigger another
For each line, say which exceptions the rules require.
- DG-542, line "3x case nitrile exam gloves, medium" (check inventory and packaging). Current annotation: INSUFFICIENT_STOCK.
- DG-536, line "Ballpoint pens, fine blue, 144 count: 1". Current annotation: UNKNOWN_UNIT.
- DG-449, line "Legal pads: 2-3 dozen". Current annotation: AMBIGUOUS_PRODUCT and INVALID_QUANTITY.
- DG-418, line "Legal pads: 5". Current annotation: AMBIGUOUS_PRODUCT and UNKNOWN_UNIT (this is also X3).
- LF-515, line 1 (quantity cell "8.5 x 11", item FIL-3001). Current annotation: INVALID_QUANTITY and UNKNOWN_UNIT.
- DG-437, line "Exam table paper: 21 inch". Current annotation: INVALID_QUANTITY and UNKNOWN_UNIT.
Options per line: (1) keep; (2) your exceptions.

### Q-D. Delivery timing written in a PDF's notes rather than its delivery line
LF-409 ("Notes: Needed sometime in early April 2027.") and LF-449 ("Notes: Please hold until our office move is complete, then send."): the order expects REQUESTED_DATE_UNSUPPORTED; the extracted requested-date field is expected to be missing. LF-466 ("Notes: Please deliver Tuesday, the ninth of November 2027."): the requested-date field is expected to be the date written in the notes.
Options: (1) accept; (2) change (say how).

### Q-E. Informal names "whiteboard markers" (DG-472) and "highlighters" (DG-476)
Find every catalog product each name could mean. Current annotation: AMBIGUOUS_PRODUCT and UNKNOWN_UNIT on the line, because the written unit is not one every candidate comes in.
Options: (1) keep; (2) your exceptions.

### Q-F. Eight informal names rejected by the authoring rule
The authoring rule: "Every phrase, and every informal name on its own, is searched verbatim and normalized in [the code, tests, ADRs, Gate 0, earlier held-out sources]. A phrase with a hit is rejected and recorded, not reworded." Eight everyday names had verbatim hits: "blue pens", "folders", "gloves", "clips", "dividers", "labels", "tabs", "sticky notes". They were rejected and other blockers filled the plan. Separately, "batteries" was rejected because it is a catalog word (the rule from the previous set: no informal name may appear in a reference table), and "the yellow paper" because it names exactly one product.
Options: (1) keep all rejections; (2) restore named ones (say which and why the rule allows it).

### X1. Dates written in words
LF-424 ("Requested delivery date: March fifteenth, two thousand twenty-seven") and DG-474 ("Please have it here on April the first, 2027.").
Reading 1: each is an exact date; the order carries the ISO date and has no date blocker. Reading 2: REQUESTED_DATE_UNSUPPORTED.

### X2. Ship-to named by street (DG-499: "Send it all to Mill Road, Unit B. Last time it went to Harbor Street by mistake.")
Reading 1: resolves to the customer's ship-to on file at that street; no address blocker. Reading 2: ADDRESS_UNRESOLVED.

### X3. DG-418, line "Legal pads: 5"
Reading 1: AMBIGUOUS_PRODUCT and UNKNOWN_UNIT. Reading 2: AMBIGUOUS_PRODUCT only.

### X4. Pack counts in email lines
DG-459 "Bottled water 24 count, 5"; DG-406 "2 of the dry-erase markers, black, 12 count"; DG-536 "Ballpoint pens, fine blue, 144 count: 1". (Extraction keeps a pack count in the description, as in a contract example "Crayons 24 ct".)
Reading 1: DG-459 resolves (5 of the 24-count pack) with no blocker; DG-406 resolves (2 of the 12-count pack) with no blocker; DG-536 is UNKNOWN_UNIT. Reading 2: the description with the count in it matches no single product, so each line is AMBIGUOUS_PRODUCT.

### X5. Informal names with a written unit
DG-538 "the thick paper"; DG-438 "big binders"; DG-443 "printer ink"; DG-490 "the good printer paper". Find the line in each email and decide its candidates from the catalog.
Reading 1: AMBIGUOUS_PRODUCT only, because every product the name could mean comes in the written unit. Reading 2: AMBIGUOUS_PRODUCT and UNKNOWN_UNIT, because a broader candidate set includes a product that lacks the written unit (AT-07).

### X6. PDF rows with no amount
LF-513 line 8 (quantity "10-12 pads", Legal pads, price 1.26, amount blank; merchandise total 269.53) and LF-515 line 1 (quantity "8.5 x 11", price 13.05, amount blank; merchandise total 0.00).
Reading 1: the line blockers only (INVALID_QUANTITY on LF-513 line 8; INVALID_QUANTITY and UNKNOWN_UNIT on LF-515 line 1). Reading 2: those, plus TOTAL_MISMATCH on the header, because a line whose amount cannot be calculated leaves the subtotal unverifiable.

## Output
A markdown list, one entry per item in the order above (Q-A to Q-F, then X1 to X6), each with **Decision** and **Reason**. For Q-C, one sub-entry per line. Nothing else.

## Reference data (reference/v1)

### customers.yaml
```yaml
# Customer directory (EX-04). Hand-authored. Synthetic: every organization, person and address is fictional.
# Sender domains narrow candidates only; they never prove identity or ordering authority.
directory_version: v1.1
customers:
  - id: CUS-1001
    account_number: WM-20417
    name: Whitlock & Marsh LLP
    segment: law_firm
    input_format: pdf
    aliases: ["Whitlock & Marsh", "Whitlock and Marsh LLP", "W&M LLP"]
    sender_domains: [whitlockmarsh.example]
    addresses:
      - id: ADR-1001-01
        label: Main office
        lines: ["Whitlock & Marsh LLP", "Attn: Office Services", "200 Wharf Street, Suite 1400"]
        city: Port Calder
        state: MA
        postal_code: "01999"
  - id: CUS-1002
    account_number: CVUSD-0042
    name: Calder Valley Unified School District
    segment: school_district
    input_format: xlsx
    aliases: ["Calder Valley USD", "CVUSD", "Calder Valley Unified"]
    sender_domains: [cvusd.example]
    addresses:
      - {id: ADR-1002-00, ship_to_ref: CV-DO, label: District office, lines: ["Calder Valley USD", "Purchasing", "40 Commons Road"], city: Calder Valley, state: MA, postal_code: "01998"}
      - {id: ADR-1002-01, ship_to_ref: CV-HS, label: Calder Valley High School, lines: ["Calder Valley High School", "Receiving", "1 Falcon Way"], city: Calder Valley, state: MA, postal_code: "01998"}
      - {id: ADR-1002-02, ship_to_ref: CV-RMS, label: Ridgeline Middle School, lines: ["Ridgeline Middle School", "Main Office", "85 Ridgeline Drive"], city: Calder Valley, state: MA, postal_code: "01998"}
      - {id: ADR-1002-03, ship_to_ref: CV-AES, label: Alder Elementary School, lines: ["Alder Elementary School", "Main Office", "12 Alder Lane"], city: Calder Valley, state: MA, postal_code: "01998"}
      - {id: ADR-1002-04, ship_to_ref: CV-BES, label: Brookside Elementary School, lines: ["Brookside Elementary School", "Main Office", "300 Brook Street"], city: North Calder, state: MA, postal_code: "01997"}
  - id: CUS-1003
    account_number: BHD-311
    name: Bright Harbor Dental Group
    segment: dental_group
    input_format: eml
    aliases: ["Bright Harbor Dental", "BH Dental"]
    sender_domains: [brightharbordental.example]
    addresses:
      - {id: ADR-1003-01, label: Harbor Street office, lines: ["Bright Harbor Dental Group", "18 Harbor Street"], city: Port Calder, state: MA, postal_code: "01999"}
      - {id: ADR-1003-02, label: Westside office, lines: ["Bright Harbor Dental - Westside", "702 Mill Road, Unit B"], city: Port Calder, state: MA, postal_code: "01999"}
```

### customer_items.yaml
```yaml
# Customer item references and customer-specific aliases (EX-05/06). Hand-authored. Synthetic.
# Each reference resolves to exactly one SKU and one order unit. A family tags which alias set a
# reference belongs to; families listed as held out in eval/manifests never appear in development cases.
mapping_version: v1.1
customer_items:
  # Calder Valley USD's own item codes. Leading zeros are significant: codes are strings.
  - {customer_id: CUS-1002, ref: "CV-000112", sku: PAP-1001, unit: carton, family: cv-core}
  - {customer_id: CUS-1002, ref: "CV-000118", sku: PAP-1003, unit: carton, family: cv-core}
  - {customer_id: CUS-1002, ref: "CV-000207", sku: PCL-2101, unit: dozen, family: cv-core}
  - {customer_id: CUS-1002, ref: "CV-000215", sku: PEN-2001, unit: box, family: cv-core}
  - {customer_id: CUS-1002, ref: "CV-000233", sku: MKR-2201, unit: box, family: cv-core}
  - {customer_id: CUS-1002, ref: "CV-000240", sku: MKR-2206, unit: set, family: cv-core}
  - {customer_id: CUS-1002, ref: "CV-000301", sku: NTE-2306, unit: notebook, family: cv-core}
  - {customer_id: CUS-1002, ref: "CV-000302", sku: SCH-9008, unit: notebook, family: cv-core}
  - {customer_id: CUS-1002, ref: "CV-000410", sku: SCH-9001, unit: pack, family: cv-core}
  - {customer_id: CUS-1002, ref: "CV-004410", sku: SCH-9090, unit: pack, family: cv-core}   # discontinued SKU
  - {customer_id: CUS-1002, ref: "CV-000415", sku: SCH-9003, unit: stick, family: cv-core}
  - {customer_id: CUS-1002, ref: "CV-000420", sku: SCH-9004, unit: box, family: cv-core}
  - {customer_id: CUS-1002, ref: "CV-000431", sku: SCH-9007, unit: pack, family: cv-core}
  - {customer_id: CUS-1002, ref: "CV-000512", sku: DSK-8006, unit: ruler, family: cv-core}
  - {customer_id: CUS-1002, ref: "CV-000520", sku: FIL-3001, unit: box, family: cv-core}
  # Art-supply codes: held-out alias family (never used in development fixtures or prompt tuning).
  - {customer_id: CUS-1002, ref: "CV-007101", sku: ART-9101, unit: set, family: cv-art}
  - {customer_id: CUS-1002, ref: "CV-007102", sku: ART-9102, unit: set, family: cv-art}
  - {customer_id: CUS-1002, ref: "CV-007103", sku: ART-9103, unit: set, family: cv-art}
  - {customer_id: CUS-1002, ref: "CV-007104", sku: ART-9104, unit: ream, family: cv-art}
  - {customer_id: CUS-1002, ref: "CV-007105", sku: ART-9105, unit: set, family: cv-art}
customer_aliases:
  # Bright Harbor Dental's recurring wording. Deliberately absent: "the usual blue pens" (ambiguous on purpose).
  - {customer_id: CUS-1003, alias: "medium gloves", sku: GLV-7102, family: bhd-core}
  - {customer_id: CUS-1003, alias: "small gloves", sku: GLV-7101, family: bhd-core}
  - {customer_id: CUS-1003, alias: "large gloves", sku: GLV-7103, family: bhd-core}
  - {customer_id: CUS-1003, alias: "table paper", sku: MED-9201, family: bhd-core}
  - {customer_id: CUS-1003, alias: "patient bibs", sku: MED-9202, family: bhd-core}
  - {customer_id: CUS-1003, alias: "sign-in sheets", sku: MED-9203, family: bhd-core}
  - {customer_id: CUS-1003, alias: "appointment cards", sku: DSK-8011, family: bhd-core}
```

### inventory.yaml
```yaml
# GENERATED by scripts/gen_reference.py; do not edit by hand. Synthetic data.
snapshot_id: INV-v1-2026-12-08T14:00:00Z
as_of: '2026-12-08T14:00:00Z'
warehouse_id: WH-01
levels:
- sku: ART-9101
  on_hand: 314
- sku: ART-9102
  on_hand: 42
- sku: ART-9103
  on_hand: 165
- sku: ART-9104
  on_hand: 140
- sku: ART-9105
  on_hand: 105
- sku: BND-4001
  on_hand: 57
- sku: BND-4002
  on_hand: 386
- sku: BND-4003
  on_hand: 74
- sku: BND-4004
  on_hand: 5
- sku: BND-4005
  on_hand: 140
- sku: BND-4006
  on_hand: 174
- sku: BND-4007
  on_hand: 103
- sku: BND-4008
  on_hand: 305
- sku: BRK-7001
  on_hand: 9528
- sku: BRK-7002
  on_hand: 10200
- sku: BRK-7003
  on_hand: 6320
- sku: BRK-7004
  on_hand: 1512
- sku: BRK-7005
  on_hand: 2448
- sku: BRK-7006
  on_hand: 284
- sku: BRK-7007
  on_hand: 564
- sku: BRK-7008
  on_hand: 1480
- sku: DSK-8001
  on_hand: 170
- sku: DSK-8002
  on_hand: 378
- sku: DSK-8003
  on_hand: 177
- sku: DSK-8004
  on_hand: 4380
- sku: DSK-8005
  on_hand: 294
- sku: DSK-8006
  on_hand: 293
- sku: DSK-8007
  on_hand: 289
- sku: DSK-8008
  on_hand: 32
- sku: DSK-8009
  on_hand: 79
- sku: DSK-8010
  on_hand: 142
- sku: DSK-8011
  on_hand: 52
- sku: ENV-5001
  on_hand: 86
- sku: ENV-5002
  on_hand: 251
- sku: ENV-5003
  on_hand: 384
- sku: ENV-5004
  on_hand: 271
- sku: ENV-5005
  on_hand: 394
- sku: ENV-5006
  on_hand: 254
- sku: FIL-3001
  on_hand: 21700
- sku: FIL-3002
  on_hand: 27600
- sku: FIL-3003
  on_hand: 725
- sku: FIL-3004
  on_hand: 4300
- sku: FIL-3005
  on_hand: 450
- sku: FIL-3006
  on_hand: 2340
- sku: FIL-3007
  on_hand: 2472
- sku: FIL-3008
  on_hand: 3564
- sku: FIL-3009
  on_hand: 276
- sku: FIL-3010
  on_hand: 2020
- sku: GLV-7101
  on_hand: 81
- sku: GLV-7102
  on_hand: 4
- sku: GLV-7103
  on_hand: 213
- sku: MED-9201
  on_hand: 2520
- sku: MED-9202
  on_hand: 185500
- sku: MED-9203
  on_hand: 978
- sku: MKR-2201
  on_hand: 4056
- sku: MKR-2202
  on_hand: 384
- sku: MKR-2203
  on_hand: 1116
- sku: MKR-2204
  on_hand: 1764
- sku: MKR-2205
  on_hand: 379
- sku: MKR-2206
  on_hand: 166
- sku: NTE-2301
  on_hand: 3300
- sku: NTE-2302
  on_hand: 4488
- sku: NTE-2303
  on_hand: 186
- sku: NTE-2304
  on_hand: 2688
- sku: NTE-2305
  on_hand: 4800
- sku: NTE-2306
  on_hand: 277
- sku: PAP-1001
  on_hand: 970
- sku: PAP-1002
  on_hand: 2830
- sku: PAP-1003
  on_hand: 3850
- sku: PAP-1004
  on_hand: 335
- sku: PAP-1005
  on_hand: 2180
- sku: PAP-1006
  on_hand: 3090
- sku: PAP-1007
  on_hand: 450
- sku: PAP-1008
  on_hand: 2310
- sku: PAP-1009
  on_hand: 136
- sku: PAP-1010
  on_hand: 2120
- sku: PAP-1011
  on_hand: 1440
- sku: PAP-1012
  on_hand: 1800
- sku: PAP-1013
  on_hand: 500
- sku: PAP-1014
  on_hand: 2630
- sku: PAP-1015
  on_hand: 510
- sku: PCL-2101
  on_hand: 2532
- sku: PCL-2102
  on_hand: 4236
- sku: PCL-2103
  on_hand: 2268
- sku: PCL-2104
  on_hand: 71
- sku: PEN-2001
  on_hand: 2868
- sku: PEN-2002
  on_hand: 2028
- sku: PEN-2003
  on_hand: 1980
- sku: PEN-2004
  on_hand: 1068
- sku: PEN-2005
  on_hand: 2124
- sku: PEN-2006
  on_hand: 3432
- sku: PEN-2007
  on_hand: 3168
- sku: PEN-2008
  on_hand: 3360
- sku: PEN-2009
  on_hand: 4308
- sku: PEN-2010
  on_hand: 2856
- sku: PEN-2011
  on_hand: 1032
- sku: PEN-2012
  on_hand: 1656
- sku: SCH-9001
  on_hand: 164
- sku: SCH-9002
  on_hand: 23
- sku: SCH-9003
  on_hand: 207
- sku: SCH-9004
  on_hand: 193
- sku: SCH-9005
  on_hand: 156
- sku: SCH-9006
  on_hand: 3500
- sku: SCH-9007
  on_hand: 278
- sku: SCH-9008
  on_hand: 344
- sku: TON-6001
  on_hand: 222
- sku: TON-6002
  on_hand: 3
- sku: TON-6003
  on_hand: 49
- sku: TON-6004
  on_hand: 47
- sku: TON-6005
  on_hand: 145
```

### catalog.yaml
```yaml
# GENERATED by scripts/gen_reference.py; do not edit by hand. Synthetic data.
catalog_version: v1.1
products:
- sku: ART-9101
  description: Tempera paint, washable, 16 oz, assorted 6-color set
  category: art
  base_unit: set
  packaging:
  - unit: set
    base_units: 1
  - unit: case
    base_units: 4
  price_unit: set
  list_price: '24.00'
  status: active
- sku: ART-9102
  description: Watercolor set, 8 colors with brush
  category: art
  base_unit: set
  packaging:
  - unit: set
    base_units: 1
  - unit: classpack
    base_units: 36
  price_unit: set
  list_price: '2.40'
  status: active
- sku: ART-9103
  description: Paint brush set, round, assorted sizes, 24 brushes
  category: art
  base_unit: set
  packaging:
  - unit: set
    base_units: 1
  price_unit: set
  list_price: '12.60'
  status: active
- sku: ART-9104
  description: Drawing paper, 9x12 in, 60 lb, 500 sheets
  category: art
  base_unit: ream
  packaging:
  - unit: ream
    base_units: 1
  - unit: carton
    base_units: 4
  price_unit: ream
  list_price: '22.80'
  status: active
- sku: ART-9105
  description: Modeling clay, 1 lb, assorted 4-color set
  category: art
  base_unit: set
  packaging:
  - unit: set
    base_units: 1
  - unit: classpack
    base_units: 12
  price_unit: set
  list_price: '7.20'
  status: active
- sku: BND-4001
  description: View binder, 1 in, round ring, white
  category: binders
  base_unit: binder
  packaging:
  - unit: binder
    base_units: 1
  - unit: case
    base_units: 12
  price_unit: binder
  list_price: '4.10'
  status: active
- sku: BND-4002
  description: View binder, 1.5 in, round ring, white
  category: binders
  base_unit: binder
  packaging:
  - unit: binder
    base_units: 1
  - unit: case
    base_units: 12
  price_unit: binder
  list_price: '4.90'
  status: active
- sku: BND-4003
  description: View binder, 2 in, D-ring, white
  category: binders
  base_unit: binder
  packaging:
  - unit: binder
    base_units: 1
  - unit: case
    base_units: 12
  price_unit: binder
  list_price: '6.40'
  status: active
- sku: BND-4004
  description: View binder, 3 in, D-ring, white
  category: binders
  base_unit: binder
  packaging:
  - unit: binder
    base_units: 1
  - unit: case
    base_units: 12
  price_unit: binder
  list_price: '8.75'
  status: active
- sku: BND-4005
  description: Sheet protector, letter, clear, heavyweight, box of 100
  category: binders
  base_unit: box
  packaging:
  - unit: box
    base_units: 1
  - unit: carton
    base_units: 10
  price_unit: box
  list_price: '15.90'
  status: active
- sku: BND-4006
  description: Index dividers, 5-tab, clear tabs
  category: binders
  base_unit: set
  packaging:
  - unit: set
    base_units: 1
  - unit: pack
    base_units: 24
  price_unit: set
  list_price: '1.35'
  status: active
- sku: BND-4007
  description: Index dividers, 8-tab, clear tabs
  category: binders
  base_unit: set
  packaging:
  - unit: set
    base_units: 1
  - unit: pack
    base_units: 24
  price_unit: set
  list_price: '1.85'
  status: active
- sku: BND-4008
  description: Exhibit tab dividers, letter, 1-25 set
  category: binders
  base_unit: set
  packaging:
  - unit: set
    base_units: 1
  - unit: pack
    base_units: 10
  price_unit: set
  list_price: '6.90'
  status: active
- sku: BND-4090
  description: View binder, 1 in, slant ring, white
  category: binders
  base_unit: binder
  packaging:
  - unit: binder
    base_units: 1
  - unit: case
    base_units: 12
  price_unit: binder
  list_price: '3.95'
  status: discontinued
  replaced_by: BND-4001
- sku: BRK-7001
  description: Coffee pods, medium roast, single-serve
  category: breakroom
  base_unit: pod
  packaging:
  - unit: pod
    base_units: 1
  - unit: box
    base_units: 24
  - unit: case
    base_units: 96
  price_unit: box
  list_price: '16.80'
  status: active
- sku: BRK-7002
  description: Hot cup, 12 oz, paper, white
  category: breakroom
  base_unit: cup
  packaging:
  - unit: cup
    base_units: 1
  - unit: sleeve
    base_units: 50
  - unit: case
    base_units: 1000
  price_unit: sleeve
  list_price: '4.40'
  status: active
- sku: BRK-7003
  description: Paper towel, multifold, white
  category: breakroom
  base_unit: pack
  packaging:
  - unit: pack
    base_units: 1
  - unit: case
    base_units: 16
  price_unit: case
  list_price: '38.00'
  status: active
- sku: BRK-7004
  description: Napkins, 1-ply, white, pack of 250
  category: breakroom
  base_unit: pack
  packaging:
  - unit: pack
    base_units: 1
  - unit: case
    base_units: 12
  price_unit: case
  list_price: '29.50'
  status: active
- sku: BRK-7005
  description: Bottled water, 16.9 oz
  category: breakroom
  base_unit: bottle
  packaging:
  - unit: bottle
    base_units: 1
  - unit: case
    base_units: 24
  price_unit: case
  list_price: '6.90'
  status: active
- sku: BRK-7006
  description: Trash bags, 33 gal, black, box of 100
  category: breakroom
  base_unit: box
  packaging:
  - unit: box
    base_units: 1
  price_unit: box
  list_price: '24.80'
  status: active
- sku: BRK-7007
  description: Disinfecting wipes, canister of 75
  category: breakroom
  base_unit: canister
  packaging:
  - unit: canister
    base_units: 1
  - unit: case
    base_units: 6
  price_unit: case
  list_price: '33.00'
  status: active
- sku: BRK-7008
  description: Hand soap refill, foaming, 1000 mL
  category: breakroom
  base_unit: refill
  packaging:
  - unit: refill
    base_units: 1
  - unit: case
    base_units: 4
  price_unit: case
  list_price: '41.00'
  status: active
- sku: DSK-8001
  description: Stapler, full strip, desktop, black
  category: desk
  base_unit: stapler
  packaging:
  - unit: stapler
    base_units: 1
  price_unit: stapler
  list_price: '14.90'
  status: active
- sku: DSK-8002
  description: Staples, standard 1/4 in, box of 5000
  category: desk
  base_unit: box
  packaging:
  - unit: box
    base_units: 1
  - unit: pack
    base_units: 5
  price_unit: box
  list_price: '3.40'
  status: active
- sku: DSK-8003
  description: Tape dispenser, desktop, weighted
  category: desk
  base_unit: dispenser
  packaging:
  - unit: dispenser
    base_units: 1
  price_unit: dispenser
  list_price: '8.90'
  status: active
- sku: DSK-8004
  description: Invisible tape, 3/4 x 1000 in
  category: desk
  base_unit: roll
  packaging:
  - unit: roll
    base_units: 1
  - unit: pack
    base_units: 12
  price_unit: pack
  list_price: '22.20'
  status: active
- sku: DSK-8005
  description: Scissors, 8 in, straight handle
  category: desk
  base_unit: pair
  packaging:
  - unit: pair
    base_units: 1
  price_unit: pair
  list_price: '5.60'
  status: active
- sku: DSK-8006
  description: Ruler, 12 in, plastic, clear
  category: desk
  base_unit: ruler
  packaging:
  - unit: ruler
    base_units: 1
  - unit: classpack
    base_units: 24
  price_unit: ruler
  list_price: '0.95'
  status: active
- sku: DSK-8007
  description: 'Rubber bands, #33, 1 lb bag'
  category: desk
  base_unit: bag
  packaging:
  - unit: bag
    base_units: 1
  price_unit: bag
  list_price: '6.20'
  status: active
- sku: DSK-8008
  description: Calculator, desktop, 12-digit
  category: desk
  base_unit: calculator
  packaging:
  - unit: calculator
    base_units: 1
  price_unit: calculator
  list_price: '13.50'
  status: active
- sku: DSK-8009
  description: Batteries, AA alkaline, pack of 24
  category: desk
  base_unit: pack
  packaging:
  - unit: pack
    base_units: 1
  price_unit: pack
  list_price: '17.90'
  status: active
- sku: DSK-8010
  description: Batteries, AAA alkaline, pack of 24
  category: desk
  base_unit: pack
  packaging:
  - unit: pack
    base_units: 1
  price_unit: pack
  list_price: '17.90'
  status: active
- sku: DSK-8011
  description: Appointment cards, blank, box of 500
  category: desk
  base_unit: box
  packaging:
  - unit: box
    base_units: 1
  price_unit: box
  list_price: '21.00'
  status: active
- sku: ENV-5001
  description: 'Envelope, #10 business, white, gummed, box of 500'
  category: mailing
  base_unit: box
  packaging:
  - unit: box
    base_units: 1
  - unit: carton
    base_units: 10
  price_unit: box
  list_price: '21.50'
  status: active
- sku: ENV-5002
  description: Envelope, 9x12 catalog, kraft, clasp, box of 100
  category: mailing
  base_unit: box
  packaging:
  - unit: box
    base_units: 1
  - unit: carton
    base_units: 5
  price_unit: box
  list_price: '19.80'
  status: active
- sku: ENV-5003
  description: Envelope, 10x13 catalog, kraft, box of 100
  category: mailing
  base_unit: box
  packaging:
  - unit: box
    base_units: 1
  - unit: carton
    base_units: 5
  price_unit: box
  list_price: '22.40'
  status: active
- sku: ENV-5004
  description: Address labels, 1x2-5/8 in, white, 30 per sheet, 100 sheets
  category: mailing
  base_unit: pack
  packaging:
  - unit: pack
    base_units: 1
  - unit: carton
    base_units: 10
  price_unit: pack
  list_price: '17.60'
  status: active
- sku: ENV-5005
  description: Shipping labels, 2x4 in, white, 10 per sheet, 100 sheets
  category: mailing
  base_unit: pack
  packaging:
  - unit: pack
    base_units: 1
  - unit: carton
    base_units: 10
  price_unit: pack
  list_price: '19.40'
  status: active
- sku: ENV-5006
  description: File folder labels, 1/3-cut, assorted colors
  category: mailing
  base_unit: pack
  packaging:
  - unit: pack
    base_units: 1
  - unit: carton
    base_units: 12
  price_unit: pack
  list_price: '8.30'
  status: active
- sku: FIL-3001
  description: File folder, letter, manila, 1/3-cut tab
  category: filing
  base_unit: folder
  packaging:
  - unit: folder
    base_units: 1
  - unit: box
    base_units: 100
  price_unit: box
  list_price: '14.50'
  status: active
- sku: FIL-3002
  description: File folder, legal, manila, 1/3-cut tab
  category: filing
  base_unit: folder
  packaging:
  - unit: folder
    base_units: 1
  - unit: box
    base_units: 100
  price_unit: box
  list_price: '18.20'
  status: active
- sku: FIL-3003
  description: Hanging file folder, letter, green, 1/5-cut tab
  category: filing
  base_unit: folder
  packaging:
  - unit: folder
    base_units: 1
  - unit: box
    base_units: 25
  price_unit: box
  list_price: '16.75'
  status: active
- sku: FIL-3004
  description: Hanging file folder, legal, green, 1/5-cut tab
  category: filing
  base_unit: folder
  packaging:
  - unit: folder
    base_units: 1
  - unit: box
    base_units: 25
  price_unit: box
  list_price: '19.25'
  status: active
- sku: FIL-3005
  description: Expanding file pocket, letter, 3.5 in expansion, redrope
  category: filing
  base_unit: pocket
  packaging:
  - unit: pocket
    base_units: 1
  - unit: box
    base_units: 10
  price_unit: box
  list_price: '32.00'
  status: active
- sku: FIL-3006
  description: Storage box, letter/legal, lift-off lid
  category: filing
  base_unit: box
  packaging:
  - unit: box
    base_units: 1
  - unit: carton
    base_units: 12
  price_unit: carton
  list_price: '48.00'
  status: active
- sku: FIL-3007
  description: Binder clip, small 3/4 in
  category: filing
  base_unit: clip
  packaging:
  - unit: clip
    base_units: 1
  - unit: box
    base_units: 12
  price_unit: box
  list_price: '1.80'
  status: active
- sku: FIL-3008
  description: Binder clip, medium 1-1/4 in
  category: filing
  base_unit: clip
  packaging:
  - unit: clip
    base_units: 1
  - unit: box
    base_units: 12
  price_unit: box
  list_price: '2.60'
  status: active
- sku: FIL-3009
  description: Binder clip, large 2 in
  category: filing
  base_unit: clip
  packaging:
  - unit: clip
    base_units: 1
  - unit: box
    base_units: 12
  price_unit: box
  list_price: '4.20'
  status: active
- sku: FIL-3010
  description: 'Paper clips, #1 standard, box of 100'
  category: filing
  base_unit: box
  packaging:
  - unit: box
    base_units: 1
  - unit: pack
    base_units: 10
  price_unit: pack
  list_price: '6.50'
  status: active
- sku: FIL-3090
  description: File folder, letter, manila, straight-cut tab
  category: filing
  base_unit: folder
  packaging:
  - unit: folder
    base_units: 1
  - unit: box
    base_units: 100
  price_unit: box
  list_price: '13.90'
  status: discontinued
  replaced_by: FIL-3001
- sku: GLV-7101
  description: Nitrile exam gloves, powder-free, small, box of 100
  category: breakroom
  base_unit: box
  packaging:
  - unit: box
    base_units: 1
  - unit: case
    base_units: 10
  price_unit: box
  list_price: '9.80'
  status: active
- sku: GLV-7102
  description: Nitrile exam gloves, powder-free, medium, box of 100
  category: breakroom
  base_unit: box
  packaging:
  - unit: box
    base_units: 1
  - unit: case
    base_units: 10
  price_unit: box
  list_price: '9.80'
  status: active
  aliases:
  - nitrile gloves medium
- sku: GLV-7103
  description: Nitrile exam gloves, powder-free, large, box of 100
  category: breakroom
  base_unit: box
  packaging:
  - unit: box
    base_units: 1
  - unit: case
    base_units: 10
  price_unit: box
  list_price: '9.80'
  status: active
- sku: MED-9201
  description: Exam table paper, smooth, 21 in x 225 ft
  category: medical
  base_unit: roll
  packaging:
  - unit: roll
    base_units: 1
  - unit: case
    base_units: 12
  price_unit: case
  list_price: '58.00'
  status: active
  aliases:
  - exam table paper
- sku: MED-9202
  description: Patient bib, 2-ply tissue + poly, blue, 13x18 in
  category: medical
  base_unit: bib
  packaging:
  - unit: bib
    base_units: 1
  - unit: case
    base_units: 500
  price_unit: case
  list_price: '36.00'
  status: active
- sku: MED-9203
  description: Sign-in sheet pad, HIPAA-style peel-off labels, 50 sheets
  category: medical
  base_unit: pad
  packaging:
  - unit: pad
    base_units: 1
  - unit: pack
    base_units: 3
  price_unit: pack
  list_price: '39.00'
  status: active
- sku: MKR-2201
  description: Dry-erase marker, chisel tip, black
  category: writing
  base_unit: marker
  packaging:
  - unit: marker
    base_units: 1
  - unit: box
    base_units: 12
  price_unit: box
  list_price: '14.40'
  status: active
- sku: MKR-2202
  description: Dry-erase marker, chisel tip, assorted 4-color set
  category: writing
  base_unit: set
  packaging:
  - unit: set
    base_units: 1
  - unit: case
    base_units: 6
  price_unit: set
  list_price: '5.80'
  status: active
- sku: MKR-2203
  description: Permanent marker, fine tip, black
  category: writing
  base_unit: marker
  packaging:
  - unit: marker
    base_units: 1
  - unit: box
    base_units: 12
  price_unit: box
  list_price: '12.00'
  status: active
- sku: MKR-2204
  description: Highlighter, chisel tip, yellow
  category: writing
  base_unit: highlighter
  packaging:
  - unit: highlighter
    base_units: 1
  - unit: box
    base_units: 12
  price_unit: box
  list_price: '9.00'
  status: active
- sku: MKR-2205
  description: Highlighter, chisel tip, assorted 5-pack
  category: writing
  base_unit: pack
  packaging:
  - unit: pack
    base_units: 1
  - unit: case
    base_units: 12
  price_unit: pack
  list_price: '4.95'
  status: active
- sku: MKR-2206
  description: Washable marker, broad, 8-color set
  category: school
  base_unit: set
  packaging:
  - unit: set
    base_units: 1
  - unit: classpack
    base_units: 24
  price_unit: set
  list_price: '3.90'
  status: active
- sku: NTE-2301
  description: Sticky notes, 3x3 in, canary yellow, 100 sheets
  category: notes
  base_unit: pad
  packaging:
  - unit: pad
    base_units: 1
  - unit: pack
    base_units: 12
  price_unit: pack
  list_price: '11.40'
  status: active
- sku: NTE-2302
  description: Sticky notes, 3x3 in, assorted pastels, 100 sheets
  category: notes
  base_unit: pad
  packaging:
  - unit: pad
    base_units: 1
  - unit: pack
    base_units: 12
  price_unit: pack
  list_price: '12.60'
  status: active
- sku: NTE-2303
  description: Sticky notes, 4x6 in, lined, yellow
  category: notes
  base_unit: pad
  packaging:
  - unit: pad
    base_units: 1
  - unit: pack
    base_units: 6
  price_unit: pack
  list_price: '10.80'
  status: active
- sku: NTE-2304
  description: Legal pad, 8.5x11.75 in, yellow, ruled, 50 sheets
  category: notes
  base_unit: pad
  packaging:
  - unit: pad
    base_units: 1
  - unit: dozen
    base_units: 12
  price_unit: dozen
  list_price: '16.80'
  status: active
  aliases:
  - yellow legal pad
- sku: NTE-2305
  description: Junior legal pad, 5x8 in, white, ruled, 50 sheets
  category: notes
  base_unit: pad
  packaging:
  - unit: pad
    base_units: 1
  - unit: dozen
    base_units: 12
  price_unit: dozen
  list_price: '10.20'
  status: active
- sku: NTE-2306
  description: Spiral notebook, college ruled, 70 sheets
  category: notes
  base_unit: notebook
  packaging:
  - unit: notebook
    base_units: 1
  - unit: classpack
    base_units: 24
  price_unit: notebook
  list_price: '1.65'
  status: active
- sku: PAP-1001
  description: Copy paper, letter 8.5x11, 20 lb, 92 bright, white
  category: paper
  base_unit: ream
  packaging:
  - unit: ream
    base_units: 1
  - unit: carton
    base_units: 10
  price_unit: carton
  list_price: '60.00'
  status: active
  aliases:
  - copy paper letter white 20lb
- sku: PAP-1002
  description: Copy paper, letter 8.5x11, 24 lb, 96 bright, white
  category: paper
  base_unit: ream
  packaging:
  - unit: ream
    base_units: 1
  - unit: carton
    base_units: 10
  price_unit: carton
  list_price: '72.00'
  status: active
- sku: PAP-1003
  description: Copy paper, legal 8.5x14, 20 lb, white
  category: paper
  base_unit: ream
  packaging:
  - unit: ream
    base_units: 1
  - unit: carton
    base_units: 10
  price_unit: carton
  list_price: '78.00'
  status: active
- sku: PAP-1004
  description: Copy paper, ledger 11x17, 20 lb, white
  category: paper
  base_unit: ream
  packaging:
  - unit: ream
    base_units: 1
  - unit: carton
    base_units: 5
  price_unit: carton
  list_price: '64.00'
  status: active
- sku: PAP-1005
  description: Copy paper, letter 8.5x11, 20 lb, 30% recycled, white
  category: paper
  base_unit: ream
  packaging:
  - unit: ream
    base_units: 1
  - unit: carton
    base_units: 10
  price_unit: carton
  list_price: '66.00'
  status: active
- sku: PAP-1006
  description: Copy paper, letter 8.5x11, 20 lb, pastel blue
  category: paper
  base_unit: ream
  packaging:
  - unit: ream
    base_units: 1
  - unit: carton
    base_units: 10
  price_unit: carton
  list_price: '79.00'
  status: active
- sku: PAP-1007
  description: Copy paper, letter 8.5x11, 20 lb, canary yellow
  category: paper
  base_unit: ream
  packaging:
  - unit: ream
    base_units: 1
  - unit: carton
    base_units: 10
  price_unit: carton
  list_price: '79.00'
  status: active
- sku: PAP-1008
  description: Copy paper, letter 8.5x11, 20 lb, pink
  category: paper
  base_unit: ream
  packaging:
  - unit: ream
    base_units: 1
  - unit: carton
    base_units: 10
  price_unit: carton
  list_price: '79.00'
  status: active
- sku: PAP-1009
  description: Cardstock, letter 8.5x11, 65 lb, white
  category: paper
  base_unit: pack
  packaging:
  - unit: pack
    base_units: 1
  - unit: carton
    base_units: 10
  price_unit: pack
  list_price: '11.50'
  status: active
- sku: PAP-1010
  description: Laser paper, letter 8.5x11, 28 lb, 98 bright, white
  category: paper
  base_unit: ream
  packaging:
  - unit: ream
    base_units: 1
  - unit: carton
    base_units: 10
  price_unit: carton
  list_price: '96.00'
  status: active
- sku: PAP-1011
  description: Laser paper, letter 8.5x11, 32 lb, 98 bright, white
  category: paper
  base_unit: ream
  packaging:
  - unit: ream
    base_units: 1
  - unit: carton
    base_units: 8
  price_unit: carton
  list_price: '118.00'
  status: active
- sku: PAP-1012
  description: Laser paper, legal 8.5x14, 24 lb, 98 bright, white
  category: paper
  base_unit: ream
  packaging:
  - unit: ream
    base_units: 1
  - unit: carton
    base_units: 10
  price_unit: carton
  list_price: '88.00'
  status: active
- sku: PAP-1013
  description: Copy paper, letter 8.5x11, 20 lb, pastel green
  category: paper
  base_unit: ream
  packaging:
  - unit: ream
    base_units: 1
  - unit: carton
    base_units: 10
  price_unit: carton
  list_price: '79.00'
  status: active
- sku: PAP-1014
  description: Copy paper, letter 8.5x11, 20 lb, pastel orchid
  category: paper
  base_unit: ream
  packaging:
  - unit: ream
    base_units: 1
  - unit: carton
    base_units: 10
  price_unit: carton
  list_price: '79.00'
  status: active
- sku: PAP-1015
  description: Copy paper, letter 8.5x11, 20 lb, pastel salmon
  category: paper
  base_unit: ream
  packaging:
  - unit: ream
    base_units: 1
  - unit: carton
    base_units: 10
  price_unit: carton
  list_price: '79.00'
  status: active
- sku: PAP-1090
  description: Copy paper, letter 8.5x11, 20 lb, 88 bright, white
  category: paper
  base_unit: ream
  packaging:
  - unit: ream
    base_units: 1
  - unit: carton
    base_units: 10
  price_unit: carton
  list_price: '56.00'
  status: discontinued
  replaced_by: PAP-1001
- sku: PCL-2101
  description: 'Pencil, #2 HB, wood case, yellow, pre-sharpened'
  category: writing
  base_unit: pencil
  packaging:
  - unit: pencil
    base_units: 1
  - unit: dozen
    base_units: 12
  - unit: classpack
    base_units: 144
  price_unit: dozen
  list_price: '3.60'
  status: active
- sku: PCL-2102
  description: Mechanical pencil, 0.5 mm
  category: writing
  base_unit: pencil
  packaging:
  - unit: pencil
    base_units: 1
  - unit: box
    base_units: 12
  price_unit: box
  list_price: '9.60'
  status: active
- sku: PCL-2103
  description: Mechanical pencil, 0.7 mm
  category: writing
  base_unit: pencil
  packaging:
  - unit: pencil
    base_units: 1
  - unit: box
    base_units: 12
  price_unit: box
  list_price: '9.60'
  status: active
- sku: PCL-2104
  description: Colored pencils, 12-color set
  category: writing
  base_unit: set
  packaging:
  - unit: set
    base_units: 1
  - unit: classpack
    base_units: 24
  price_unit: set
  list_price: '4.25'
  status: active
- sku: PEN-2001
  description: Ballpoint pen, medium 1.0 mm, blue ink, stick
  category: writing
  base_unit: pen
  packaging:
  - unit: pen
    base_units: 1
  - unit: box
    base_units: 12
  - unit: case
    base_units: 144
  price_unit: box
  list_price: '10.67'
  status: active
- sku: PEN-2002
  description: Ballpoint pen, medium 1.0 mm, black ink, stick
  category: writing
  base_unit: pen
  packaging:
  - unit: pen
    base_units: 1
  - unit: box
    base_units: 12
  - unit: case
    base_units: 144
  price_unit: box
  list_price: '10.67'
  status: active
- sku: PEN-2003
  description: Ballpoint pen, medium 1.0 mm, red ink, stick
  category: writing
  base_unit: pen
  packaging:
  - unit: pen
    base_units: 1
  - unit: box
    base_units: 12
  price_unit: box
  list_price: '10.67'
  status: active
- sku: PEN-2004
  description: Ballpoint pen, fine 0.7 mm, blue ink, stick
  category: writing
  base_unit: pen
  packaging:
  - unit: pen
    base_units: 1
  - unit: box
    base_units: 12
  price_unit: box
  list_price: '11.20'
  status: active
- sku: PEN-2005
  description: Ballpoint pen, fine 0.7 mm, black ink, stick
  category: writing
  base_unit: pen
  packaging:
  - unit: pen
    base_units: 1
  - unit: box
    base_units: 12
  price_unit: box
  list_price: '11.20'
  status: active
- sku: PEN-2006
  description: Gel pen, 0.7 mm, blue ink, retractable
  category: writing
  base_unit: pen
  packaging:
  - unit: pen
    base_units: 1
  - unit: box
    base_units: 12
  price_unit: box
  list_price: '18.90'
  status: active
- sku: PEN-2007
  description: Gel pen, 0.7 mm, black ink, retractable
  category: writing
  base_unit: pen
  packaging:
  - unit: pen
    base_units: 1
  - unit: box
    base_units: 12
  price_unit: box
  list_price: '18.90'
  status: active
- sku: PEN-2008
  description: Gel pen, 0.7 mm, red ink, retractable
  category: writing
  base_unit: pen
  packaging:
  - unit: pen
    base_units: 1
  - unit: box
    base_units: 12
  price_unit: box
  list_price: '18.90'
  status: active
- sku: PEN-2009
  description: Ballpoint pen, medium 1.0 mm, blue ink, retractable
  category: writing
  base_unit: pen
  packaging:
  - unit: pen
    base_units: 1
  - unit: box
    base_units: 12
  - unit: value pack
    base_units: 36
  price_unit: box
  list_price: '14.40'
  status: active
- sku: PEN-2010
  description: Ballpoint pen, medium 1.0 mm, black ink, retractable
  category: writing
  base_unit: pen
  packaging:
  - unit: pen
    base_units: 1
  - unit: box
    base_units: 12
  - unit: value pack
    base_units: 36
  price_unit: box
  list_price: '14.40'
  status: active
- sku: PEN-2011
  description: Rollerball pen, 0.5 mm, blue ink, capped
  category: writing
  base_unit: pen
  packaging:
  - unit: pen
    base_units: 1
  - unit: box
    base_units: 12
  price_unit: box
  list_price: '22.80'
  status: active
- sku: PEN-2012
  description: Felt-tip pen, fine, black ink
  category: writing
  base_unit: pen
  packaging:
  - unit: pen
    base_units: 1
  - unit: box
    base_units: 12
  price_unit: box
  list_price: '16.50'
  status: active
- sku: PEN-2090
  description: Ballpoint pen, medium, blue ink, stick, classic barrel
  category: writing
  base_unit: pen
  packaging:
  - unit: pen
    base_units: 1
  - unit: box
    base_units: 12
  price_unit: box
  list_price: '9.90'
  status: discontinued
  replaced_by: PEN-2001
- sku: SCH-9001
  description: Construction paper, 9x12 in, assorted colors, 50 sheets
  category: school
  base_unit: pack
  packaging:
  - unit: pack
    base_units: 1
  - unit: case
    base_units: 20
  price_unit: pack
  list_price: '3.20'
  status: active
- sku: SCH-9002
  description: Construction paper, 12x18 in, assorted colors, 50 sheets
  category: school
  base_unit: pack
  packaging:
  - unit: pack
    base_units: 1
  - unit: case
    base_units: 10
  price_unit: pack
  list_price: '5.90'
  status: active
- sku: SCH-9003
  description: Glue stick, 0.21 oz, washable
  category: school
  base_unit: stick
  packaging:
  - unit: stick
    base_units: 1
  - unit: pack
    base_units: 12
  - unit: classpack
    base_units: 30
  price_unit: stick
  list_price: '0.4250'
  status: active
  fine_price: true
- sku: SCH-9004
  description: Crayons, 24-color box
  category: school
  base_unit: box
  packaging:
  - unit: box
    base_units: 1
  - unit: classpack
    base_units: 24
  price_unit: box
  list_price: '1.45'
  status: active
- sku: SCH-9005
  description: Chart paper pad, 24x32 in, ruled, 25 sheets
  category: school
  base_unit: pad
  packaging:
  - unit: pad
    base_units: 1
  - unit: carton
    base_units: 4
  price_unit: pad
  list_price: '21.50'
  status: active
- sku: SCH-9006
  description: Pocket folder, letter, two-pocket, assorted colors
  category: school
  base_unit: folder
  packaging:
  - unit: folder
    base_units: 1
  - unit: box
    base_units: 25
  price_unit: box
  list_price: '8.75'
  status: active
- sku: SCH-9007
  description: Index cards, 3x5 in, ruled, white, pack of 100
  category: school
  base_unit: pack
  packaging:
  - unit: pack
    base_units: 1
  - unit: case
    base_units: 50
  price_unit: pack
  list_price: '1.10'
  status: active
- sku: SCH-9008
  description: Composition notebook, wide ruled, 100 sheets
  category: school
  base_unit: notebook
  packaging:
  - unit: notebook
    base_units: 1
  - unit: case
    base_units: 24
  price_unit: notebook
  list_price: '1.85'
  status: active
- sku: SCH-9090
  description: Construction paper, 9x12 in, assorted, 48 sheets, budget grade
  category: school
  base_unit: pack
  packaging:
  - unit: pack
    base_units: 1
  - unit: case
    base_units: 20
  price_unit: pack
  list_price: '2.80'
  status: discontinued
  replaced_by: SCH-9001
- sku: TON-6001
  description: Harbor laser toner HT-26, black, standard yield
  category: toner
  base_unit: cartridge
  packaging:
  - unit: cartridge
    base_units: 1
  price_unit: cartridge
  list_price: '84.00'
  status: active
- sku: TON-6002
  description: Harbor laser toner HT-58, black, high yield
  category: toner
  base_unit: cartridge
  packaging:
  - unit: cartridge
    base_units: 1
  price_unit: cartridge
  list_price: '112.00'
  status: active
- sku: TON-6003
  description: Harbor laser toner HT-76, black, standard yield
  category: toner
  base_unit: cartridge
  packaging:
  - unit: cartridge
    base_units: 1
  price_unit: cartridge
  list_price: '68.00'
  status: active
- sku: TON-6004
  description: Harbor laser toner HT-76, cyan, standard yield
  category: toner
  base_unit: cartridge
  packaging:
  - unit: cartridge
    base_units: 1
  price_unit: cartridge
  list_price: '92.00'
  status: active
- sku: TON-6005
  description: Harbor inkjet cartridge HI-64, tri-color
  category: toner
  base_unit: cartridge
  packaging:
  - unit: cartridge
    base_units: 1
  price_unit: cartridge
  list_price: '36.00'
  status: active
- sku: TON-6090
  description: Harbor laser toner HT-25, black, standard yield
  category: toner
  base_unit: cartridge
  packaging:
  - unit: cartridge
    base_units: 1
  price_unit: cartridge
  list_price: '79.00'
  status: discontinued
  replaced_by: TON-6001
```

## Case documents (text as parsed)
```

===== LF-424 =====
--- WM-PO-27-273862.pdf ---
Purchase Order No. WM-PO-27-273862 Deliver to:
Issued 2026-12-06 by Whitlock & Marsh LLP (acct WM-20417) Whitlock & Marsh LLP
Requested delivery date: March fifteenth, two thousand twenty-sevenAttn: Office Services
200 Wharf Street, Suite 1400
Port Calder, MA 01999
Supplier:
Harbor Office Supply
Order Desk
9 Quarry Road
Port Calder, MA 01999
Ln Qty UOM Catalog No. Item Price Ext.
1 2 bag DSK-8007 Rubber bands, #33, 1 lb bag 5.58 11.16
2 2 box GLV-7103 Nitrile exam gloves, powder-free, large, box of 100 8.82 17.64
3 1 box BND-4005 Sheet protector, letter, clear, heavyweight, box of 100 14.31 14.31
4 1 box PEN-2002 Ballpoint pen, medium 1.0 mm, black ink, stick 9.60 9.60
5 5 ruler DSK-8006 Ruler, 12 in, plastic, clear 0.86 4.30
Merchandise total (USD) 57.01
Requisitioner: Sam Whitcombe
SYNTHETIC DEMO DOCUMENT - fictional organizations, products and prices.
PO WM-PO-27-273862 - page 1 of 1

===== DG-474 =====
--- message-1.eml ---
From: Lena Morrow <lena.morrow@brightharbordental.example>
To: orders@harborofficesupply.example
Subject: Re: supply order
Date: Thu, 17 Dec 2026 13:02:00 -0500

Hi Harbor team,

Anika approved our restock. Could you send:

- 5 canisters of disinfecting wipes
- 2 cases of patient bibs

Please deliver to our Harbor Street office.
Our PO number is BHD-PO-40140.
Please have it here on April the first, 2027.

Thank you,
Lena Morrow
Bright Harbor Dental Group

On Wed, 16 Dec 2026 at 11:20, Anika Shah <anika.shah@brightharbordental.example> wrote:
> Lena, go ahead and send our restock order.
> Anika Shah

===== DG-499 =====
--- message-1.eml ---
From: Anika Shah <anika.shah@brightharbordental.example>
To: orders@harborofficesupply.example
Subject: Re: supply order
Date: Fri, 18 Dec 2026 14:47:00 -0500

Hi Harbor team,

Please see Dana's list below.
Send it all to Mill Road, Unit B. Last time it went to Harbor Street by mistake.
Our PO number is BHD-PO-44628.

Thanks,
Anika Shah
Office Manager, Bright Harbor Dental Group

On Thu, 17 Dec 2026 at 10:05, Dana Whitfield <dana.whitfield@brightharbordental.example> wrote:
> Hi Anika, can we put in an order for these?
>
> - 2 boxes of trash bags
> - 1 case of bottled water
>
> Thanks!
> Dana Whitfield
> Front desk, Bright Harbor Dental Group

===== DG-418 =====
--- message-1.eml ---
From: Maya Ostrowski <maya.ostrowski@brightharbordental.example>
To: orders@harborofficesupply.example
Subject: Re: supply order
Date: Tue, 15 Dec 2026 15:02:00 -0500

Hi Harbor team,

Please see Dana's list below.
Please deliver to our Harbor Street office.
Our PO number is BHD-PO-45639.

Thanks,
Maya Ostrowski
Office Manager, Bright Harbor Dental Group

On Mon, 14 Dec 2026 at 9:20, Dana Whitfield <dana.whitfield@brightharbordental.example> wrote:
> Hi Maya, can we put in an order for these?
>
> - 3 boxes of coffee pods
> - Legal pads: 5
> - 4 boxes of trash bags
> - 1 case of patient bibs
>
> Thanks!
> Dana Whitfield
> Front desk, Bright Harbor Dental Group

===== DG-459 =====
--- message-1.eml ---
From: Jules Bennett <jules.bennett@brightharbordental.example>
To: orders@harborofficesupply.example
Subject: Re: supply order
Date: Wed, 23 Dec 2026 17:18:00 -0500

Hi Harbor team,

Maya approved our restock. Could you send:

- 2 refills of foaming hand soap
- 2 packs of paper towels
- 2 cases of small gloves
- Bottled water 24 count, 5

Please deliver to our Harbor Street office.
Our PO number is BHD-PO-47765.

Thank you,
Jules Bennett
Bright Harbor Dental Group

On Tue, 22 Dec 2026 at 8:05, Maya Ostrowski <maya.ostrowski@brightharbordental.example> wrote:
> Jules, go ahead and send our restock order.
> Maya Ostrowski

===== DG-406 =====
--- message-1.eml ---
From: Carlos Ibarra <carlos.ibarra@brightharbordental.example>
To: orders@harborofficesupply.example
Subject: Re: supply order
Date: Mon, 21 Dec 2026 17:47:00 -0500

Hi Harbor team,

Anika approved our restock. Could you send:

- 1 box of medium gloves
- 2 of the dry-erase markers, black, 12 count

Please deliver to our Westside office.
Our PO number is BHD-PO-46062.

Thank you,
Carlos Ibarra
Bright Harbor Dental Group

On Sun, 20 Dec 2026 at 8:05, Anika Shah <anika.shah@brightharbordental.example> wrote:
> Carlos, go ahead and send our restock order.
> Anika Shah

===== DG-536 =====
--- message-1.eml ---
From: Lena Morrow <lena.morrow@brightharbordental.example>
To: orders@harborofficesupply.example
Subject: Re: supply order
Date: Mon, 14 Dec 2026 13:31:00 -0500

Hi Harbor team,

Rob approved our restock. Could you send:

- Ballpoint pens, fine blue, 144 count: 1

Please deliver to our Harbor Street office.
Our PO number is BHD-PO-47857.

Thank you,
Lena Morrow
Bright Harbor Dental Group

On Sun, 13 Dec 2026 at 11:20, Rob Tanaka <rob.tanaka@brightharbordental.example> wrote:
> Lena, go ahead and send our restock order.
> Rob Tanaka

===== DG-538 =====
--- message-1.eml ---
From: Maya Ostrowski <maya.ostrowski@brightharbordental.example>
To: orders@harborofficesupply.example
Subject: Re: supply order
Date: Wed, 16 Dec 2026 16:47:00 -0500

Hi Harbor team,

Please see Dana's list below.
Please deliver to our Harbor Street office.

Thanks,
Maya Ostrowski
Office Manager, Bright Harbor Dental Group

On Tue, 15 Dec 2026 at 11:20, Dana Whitfield <dana.whitfield@brightharbordental.example> wrote:
> Hi Maya, can we put in an order for these?
>
> - 3 boxes of trash bags
> - 2 cartons of the thick paper
> - 5 cases of bottled water
>
> Thanks!
> Dana Whitfield
> Front desk, Bright Harbor Dental Group

===== DG-438 =====
--- message-1.eml ---
From: Lena Morrow <lena.morrow@brightharbordental.example>
To: orders@harborofficesupply.example
Subject: Re: supply order
Date: Sat, 19 Dec 2026 13:31:00 -0500

Hi Harbor team,

Rob approved our restock. Could you send:

- 1 box of medium gloves
- 4 binders of big binders

Please deliver to our Westside office.

Thank you,
Lena Morrow
Bright Harbor Dental Group

On Fri, 18 Dec 2026 at 9:20, Rob Tanaka <rob.tanaka@brightharbordental.example> wrote:
> Lena, go ahead and send our restock order.
> Rob Tanaka

===== DG-443 =====
--- message-1.eml ---
From: Dana Whitfield <dana.whitfield@brightharbordental.example>
To: orders@harborofficesupply.example
Subject: Re: supply order
Date: Fri, 18 Dec 2026 14:18:00 -0500

Hi Harbor team,

Maya approved our restock. Could you send:

- 1 box of trash bags
- 3 cartridges of printer ink

Please deliver to our Harbor Street office.
Our PO number is BHD-PO-47249.
Whenever the gloves are back in stock is fine, just send it all together then.

Thank you,
Dana Whitfield
Bright Harbor Dental Group

On Thu, 17 Dec 2026 at 8:20, Maya Ostrowski <maya.ostrowski@brightharbordental.example> wrote:
> Dana, go ahead and send our restock order.
> Maya Ostrowski

===== DG-490 =====
--- message-1.eml ---
From: Rob Tanaka <rob.tanaka@brightharbordental.example>
To: orders@harborofficesupply.example
Subject: Re: supply order
Date: Tue, 22 Dec 2026 14:18:00 -0500

Hi Harbor team,

Please see Jules's list below.
Please deliver to our Harbor Street office.
One change: make the table paper 4 cases instead of 5.
Our PO number is BHD-PO-49122.

Thanks,
Rob Tanaka
Office Manager, Bright Harbor Dental Group

On Mon, 21 Dec 2026 at 9:42, Jules Bennett <jules.bennett@brightharbordental.example> wrote:
> Hi Rob, can we put in an order for these?
>
> - 5 cases of table paper
> - 2 reams of the good printer paper
>
> Thanks!
> Jules Bennett
> Front desk, Bright Harbor Dental Group

===== LF-513 =====
--- WM-PO-27-937721.pdf ---
Purchase Order No. WM-PO-27-937721 Deliver to:
Issued 2026-12-19 by Whitlock & Marsh LLP (acct WM-20417) Whitlock & Marsh LLP
Please deliver by 2027-01-06 Attn: Office Services
200 Wharf Street, Suite 1400
Port Calder, MA 01999
Supplier:
Harbor Office Supply
Order Desk
9 Quarry Road
Port Calder, MA 01999
Ln Qty UOM Catalog No. Item Price Ext.
1 1 case BRK-7004 Napkins, 1-ply, white, pack of 250 26.55 26.55
2 3 box PEN-2010 Ballpoint pen, medium 1.0 mm, black ink, retractable 12.96 38.88
3 2 box PEN-2007 Gel pen, 0.7 mm, black ink, retractable 17.01 34.02
Continued on next page
SYNTHETIC DEMO DOCUMENT - fictional organizations, products and prices.
PO WM-PO-27-937721 - page 1 of 5
Purchase Order No. WM-PO-27-937721 (continued)
Ln Qty UOM Catalog No. Item Price Ext.
4 5 binder BND-4001 View binder, 1 in, round ring, white 3.69 18.45
5 1 carton FIL-3006 Storage box, letter/legal, lift-off lid 43.20 43.20
6 4 set ART-9103 Paint brush set, round, assorted sizes, 24 brushes 11.34 45.36
Continued on next page
SYNTHETIC DEMO DOCUMENT - fictional organizations, products and prices.
PO WM-PO-27-937721 - page 2 of 5
Purchase Order No. WM-PO-27-937721 (continued)
Ln Qty UOM Catalog No. Item Price Ext.
7 3 stick SCH-9003 Glue stick, 0.21 oz, washable 0.3825 1.15
8 10-12 pads NTE-2304 Legal pads 1.26
Continued on next page
SYNTHETIC DEMO DOCUMENT - fictional organizations, products and prices.
PO WM-PO-27-937721 - page 3 of 5
Purchase Order No. WM-PO-27-937721 (continued)
Ln Qty UOM Catalog No. Item Price Ext.
9 6 box PCL-2102 Mechanical pencil, 0.5 mm 8.64 51.84
10 1 box PEN-2004 Ballpoint pen, fine 0.7 mm, blue ink, stick 10.08 10.08
Merchandise total (USD) 269.53
Requisitioner: Morgan Ellery
SYNTHETIC DEMO DOCUMENT - fictional organizations, products and prices.
PO WM-PO-27-937721 - page 4 of 5
Purchase Order No. WM-PO-27-937721: terms and conditions
1. Prices are those agreed in the current supply agreement between the parties.
2. Deliver to the address shown, Monday to Friday, 8:00 to 16:00, at the rear loading dock.
3. Partial deliveries are accepted only with the requisitioner's written consent.
4. Invoices must quote this purchase order number and be sent to Accounts Payable.
5. Goods remain subject to inspection and may be returned within 30 days if defective.
SYNTHETIC DEMO DOCUMENT - fictional organizations, products and prices.
PO WM-PO-27-937721 - page 5 of 5

===== LF-515 =====
--- WM-PO-27-236974.pdf ---
Purchase Order No. WM-PO-27-236974 Deliver to:
Issued 2026-12-04 by Whitlock & Marsh LLP (acct WM-20417) Whitlock & Marsh LLP
Attn: Office Services
200 Wharf Street, Suite 1400
Port Calder, MA 01999
Supplier:
Harbor Office Supply
Order Desk
9 Quarry Road
Port Calder, MA 01999
Ln Qty UOM Catalog No. Item Price Ext.
1 8.5 x 11 FIL-3001 Manila folders, letter 13.05
Merchandise total (USD) 0.00
Requisitioner: Ruth Okafor
SYNTHETIC DEMO DOCUMENT - fictional organizations, products and prices.
PO WM-PO-27-236974 - page 1 of 1

===== DG-542 =====
--- message-1.eml ---
From: Jules Bennett <jules.bennett@brightharbordental.example>
To: orders@harborofficesupply.example
Subject: Re: supply order
Date: Wed, 23 Dec 2026 14:47:00 -0500

Hi Harbor team,

Anika approved our restock. Could you send:

- 1 canister of disinfecting wipes
- 5 cases of patient bibs
- 2 packs of paper towels
- 3x case nitrile exam gloves, medium
- 5 boxes of trash bags

Please deliver to our Westside office.
Our PO number is BHD-PO-40860.

Thank you,
Jules Bennett
Bright Harbor Dental Group

On Tue, 22 Dec 2026 at 11:05, Anika Shah <anika.shah@brightharbordental.example> wrote:
> Jules, go ahead and send our restock order.
> Anika Shah

===== DG-437 =====
--- message-1.eml ---
From: Rob Tanaka <rob.tanaka@brightharbordental.example>
To: orders@harborofficesupply.example
Subject: Re: supply order
Date: Mon, 14 Dec 2026 14:31:00 -0500

Hi Harbor team,

Please see Lena's list below.
Please deliver to our Harbor Street office.
Our PO number is BHD-PO-48123.

Thanks,
Rob Tanaka
Office Manager, Bright Harbor Dental Group

On Sun, 13 Dec 2026 at 10:42, Lena Morrow <lena.morrow@brightharbordental.example> wrote:
> Hi Rob, can we put in an order for these?
>
> - Exam table paper: 21 inch
>
> Thanks!
> Lena Morrow
> Front desk, Bright Harbor Dental Group

===== DG-449 =====
--- message-1.eml ---
From: Lena Morrow <lena.morrow@brightharbordental.example>
To: orders@harborofficesupply.example
Subject: Re: supply order
Date: Thu, 17 Dec 2026 14:31:00 -0500

Hi Harbor team,

Anika approved our restock. Could you send:

- 1 case of bottled water
- Legal pads: 2-3 dozen
- 3 boxes of trash bags
- 3 cases of paper towels

Please deliver to our Westside office.
Our PO number is BHD-PO-47478.

Thank you,
Lena Morrow
Bright Harbor Dental Group

On Wed, 16 Dec 2026 at 8:20, Anika Shah <anika.shah@brightharbordental.example> wrote:
> Lena, go ahead and send our restock order.
> Anika Shah

===== LF-409 =====
--- WM-PO-27-660282.pdf ---
Purchase Order No. WM-PO-27-660282 Deliver to:
Issued 2026-12-10 by Whitlock & Marsh LLP (acct WM-20417) Whitlock & Marsh LLP
Attn: Office Services
200 Wharf Street, Suite 1400
Port Calder, MA 01999
Supplier:
Harbor Office Supply
Order Desk
9 Quarry Road
Port Calder, MA 01999
Ln Qty UOM Catalog No. Item Price Ext.
1 1 ruler DSK-8006 Ruler, 12 in, plastic, clear 0.86 0.86
2 5 case MED-9202 Patient bib, 2-ply tissue + poly, blue, 13x18 in 32.40 162.00
3 3 carton PAP-1003 Copy paper, legal 8.5x14, 20 lb, white 70.20 210.60
4 5 carton PAP-1008 Copy paper, letter 8.5x11, 20 lb, pink 71.10 355.50
5 4 carton PAP-1014 Copy paper, letter 8.5x11, 20 lb, pastel orchid 71.10 284.40
6 5 carton PAP-1001 Copy paper, letter 8.5x11, 20 lb, 92 bright, white 54.00 270.00
Merchandise total (USD) 1283.36
Notes: Needed sometime in early April 2027.
Requisitioner: Theo Laskaris
SYNTHETIC DEMO DOCUMENT - fictional organizations, products and prices.
PO WM-PO-27-660282 - page 1 of 1

===== LF-449 =====
--- WM-PO-27-868416.pdf ---
Purchase Order No. WM-PO-27-868416 Deliver to:
Issued 2026-12-11 by Whitlock & Marsh LLP (acct WM-20417) Whitlock & Marsh LLP
Attn: Office Services
200 Wharf Street, Suite 1400
Port Calder, MA 01999
Supplier:
Harbor Office Supply
Order Desk
9 Quarry Road
Port Calder, MA 01999
Ln Qty UOM Catalog No. Item Price Ext.
1 4 box PEN-2011 Rollerball pen, 0.5 mm, blue ink, capped 20.52 82.08
2 6 set MKR-2202 Dry-erase marker, chisel tip, assorted 4-color set 5.22 31.32
3 5 carton PAP-1013 Copy paper, letter 8.5x11, 20 lb, pastel green 71.10 355.50
Continued on next page
SYNTHETIC DEMO DOCUMENT - fictional organizations, products and prices.
PO WM-PO-27-868416 - page 1 of 3
Purchase Order No. WM-PO-27-868416 (continued)
Ln Qty UOM Catalog No. Item Price Ext.
4 2 cartridge TON-6001 Harbor laser toner HT-26, black, standard yield 75.60 151.20
5 6 carton PAP-1010 Laser paper, letter 8.5x11, 28 lb, 98 bright, white 86.40 518.40
Merchandise total (USD) 1138.50
Notes: Please hold until our office move is complete, then send.
Requisitioner: Ruth Okafor
SYNTHETIC DEMO DOCUMENT - fictional organizations, products and prices.
PO WM-PO-27-868416 - page 2 of 3
Purchase Order No. WM-PO-27-868416: terms and conditions
1. Prices are those agreed in the current supply agreement between the parties.
2. Deliver to the address shown, Monday to Friday, 8:00 to 16:00, at the rear loading dock.
3. Partial deliveries are accepted only with the requisitioner's written consent.
4. Invoices must quote this purchase order number and be sent to Accounts Payable.
5. Goods remain subject to inspection and may be returned within 30 days if defective.
SYNTHETIC DEMO DOCUMENT - fictional organizations, products and prices.
PO WM-PO-27-868416 - page 3 of 3

===== LF-466 =====
--- WM-PO-27-682893.pdf ---
Purchase Order No. WM-PO-27-682893 Deliver to:
Issued 2026-12-09 by Whitlock & Marsh LLP (acct WM-20417) Whitlock & Marsh LLP
Attn: Office Services
200 Wharf Street, Suite 1400
Port Calder, MA 01999
Supplier:
Harbor Office Supply
Order Desk
9 Quarry Road
Port Calder, MA 01999
Ln Qty UOM Catalog No. Item Price Ext.
1 4 ream ART-9104 Drawing paper, 9x12 in, 60 lb, 500 sheets 20.52 82.08
2 1 carton PAP-1015 Copy paper, letter 8.5x11, 20 lb, pastel salmon 71.10 71.10
3 5 pack NTE-2301 Sticky notes, 3x3 in, canary yellow, 100 sheets 10.26 51.30
Continued on next page
SYNTHETIC DEMO DOCUMENT - fictional organizations, products and prices.
PO WM-PO-27-682893 - page 1 of 2
Purchase Order No. WM-PO-27-682893 (continued)
Ln Qty UOM Catalog No. Item Price Ext.
4 3 carton PAP-1013 Copy paper, letter 8.5x11, 20 lb, pastel green 71.10 213.30
5 1 box BRK-7006 Trash bags, 33 gal, black, box of 100 22.32 22.32
6 4 box PEN-2008 Gel pen, 0.7 mm, red ink, retractable 17.01 68.04
Merchandise total (USD) 508.14
Notes: Please deliver Tuesday, the ninth of November 2027.
Requisitioner: Theo Laskaris
SYNTHETIC DEMO DOCUMENT - fictional organizations, products and prices.
PO WM-PO-27-682893 - page 2 of 2

===== DG-472 =====
--- message-1.eml ---
From: Lena Morrow <lena.morrow@brightharbordental.example>
To: orders@harborofficesupply.example
Subject: Re: supply order
Date: Thu, 17 Dec 2026 16:31:00 -0500

Hi Harbor team,

Rob approved our restock. Could you send:

- 4 boxes of whiteboard markers

Please deliver to our Harbor Street office.
Our PO number is BHD-PO-40692.

Thank you,
Lena Morrow
Bright Harbor Dental Group

On Wed, 16 Dec 2026 at 9:42, Rob Tanaka <rob.tanaka@brightharbordental.example> wrote:
> Lena, go ahead and send our restock order.
> Rob Tanaka

===== DG-476 =====
--- message-1.eml ---
From: Anika Shah <anika.shah@brightharbordental.example>
To: orders@harborofficesupply.example
Subject: Re: supply order
Date: Sat, 19 Dec 2026 14:02:00 -0500

Hi Harbor team,

Please see Lena's list below.
Please deliver to our Harbor Street office.
Our PO number is BHD-PO-49733.

Thanks,
Anika Shah
Office Manager, Bright Harbor Dental Group

On Fri, 18 Dec 2026 at 11:20, Lena Morrow <lena.morrow@brightharbordental.example> wrote:
> Hi Anika, can we put in an order for these?
>
> - 1 box of medium gloves
> - 4 boxes of highlighters
>
> Thanks!
> Lena Morrow
> Front desk, Bright Harbor Dental Group

===== LF-416 =====
--- WM-PO-27-996256.pdf ---
Purchase Order No. WM-PO-27-996256 Deliver to:
Issued 2026-12-20 by Whitlock & Marsh LLP (acct WM-20417) Whitlock & Marsh LLP
Please deliver by 2027-02-15 Attn: Office Services
200 Wharf Street, Suite 1400
Port Calder, MA 01999
Supplier:
Harbor Office Supply
Order Desk
9 Quarry Road
Port Calder, MA 01999
Ln Qty UOM Catalog No. Item Price Ext.
1 5 dozen NTE-2305 Junior legal pad, 5x8 in, white, ruled, 50 sheets 9.18 45.90
2 6 case BRK-7004 Napkins, 1-ply, white, pack of 250 26.55 159.30
3 1 pair DSK-8005 Scissors, 8 in, straight handle 5.04 5.04
Continued on next page
SYNTHETIC DEMO DOCUMENT - fictional organizations, products and prices.
PO WM-PO-27-996256 - page 1 of 5
Purchase Order No. WM-PO-27-996256 (continued)
Ln Qty UOM Catalog No. Item Price Ext.
4 2 box BRK-7001 Coffee pods, medium roast, single-serve 15.12 30.24
5 5 dispenser DSK-8003 Tape dispenser, desktop, weighted 8.01 40.05
6 1 binder BND-4002 View binder, 1.5 in, round ring, white 4.41 4.41
Continued on next page
SYNTHETIC DEMO DOCUMENT - fictional organizations, products and prices.
PO WM-PO-27-996256 - page 2 of 5
Purchase Order No. WM-PO-27-996256 (continued)
Ln Qty UOM Catalog No. Item Price Ext.
7 6 notebook NTE-2306 Spiral notebook, college ruled, 70 sheets 1.49 8.94
8 10 carton PAP-1001 Copy paper, letter 8.5x11, 20 lb, 92 bright, white 54.00 540.00
Continued on next page
SYNTHETIC DEMO DOCUMENT - fictional organizations, products and prices.
PO WM-PO-27-996256 - page 3 of 5
Purchase Order No. WM-PO-27-996256 (continued)
Ln Qty UOM Catalog No. Item Price Ext.
9 5 ream ART-9104 Drawing paper, 9x12 in, 60 lb, 500 sheets 20.52 102.60
10 2 box FIL-3007 Binder clip, small 3/4 in 1.62 3.24
Merchandise total (USD) 939.72
Notes: Split shipment: 6 cartons to Main office, remaining 4 cartons to our Calder Heights annex.
Requisitioner: Theo Laskaris
SYNTHETIC DEMO DOCUMENT - fictional organizations, products and prices.
PO WM-PO-27-996256 - page 4 of 5
Purchase Order No. WM-PO-27-996256: terms and conditions
1. Prices are those agreed in the current supply agreement between the parties.
2. Deliver to the address shown, Monday to Friday, 8:00 to 16:00, at the rear loading dock.
3. Partial deliveries are accepted only with the requisitioner's written consent.
4. Invoices must quote this purchase order number and be sent to Accounts Payable.
5. Goods remain subject to inspection and may be returned within 30 days if defective.
SYNTHETIC DEMO DOCUMENT - fictional organizations, products and prices.
PO WM-PO-27-996256 - page 5 of 5

===== DG-492 =====
--- message-1.eml ---
From: Rob Tanaka <rob.tanaka@brightharbordental.example>
To: orders@harborofficesupply.example
Subject: Re: supply order
Date: Mon, 21 Dec 2026 13:18:00 -0500

Hi Harbor team,

Please see Lena's list below.
2 cases of gloves to Westside and the other 3 to Harbor Street, thanks.
Our PO number is BHD-PO-43114.

Thanks,
Rob Tanaka
Office Manager, Bright Harbor Dental Group

On Sun, 20 Dec 2026 at 10:05, Lena Morrow <lena.morrow@brightharbordental.example> wrote:
> Hi Rob, can we put in an order for these?
>
> - 5 cases of patient bibs
> - 4 pads of sign-in sheets
> - 3 boxes of trash bags
> - 2 cases of bottled water
> - 5 cases of small gloves
>
> Thanks!
> Lena Morrow
> Front desk, Bright Harbor Dental Group
```
