# RC1-815 Phase 1: inventory and plan for `heldout-4`

Status: Phase 1, decided with ADR 0045 (Accepted 2026-12-13; Reid deferred Q1-Q9 to the recommendations). Nothing has been authored, and no model was called.

`heldout-4` is the last held-out set for G4, and R4 is its one scored run. R4 gives the final G4 verdict either way
(decided 2026-12-13 under Reid's delegation): if blocking-exception recall is established, G4 passes; if not, G4
closes as not met, the number is published, and the case study (RC1-757) quotes it. There is no R5, and `heldout-2`
and `heldout-3` are not rescored. This file says what exists to build on, what has to change, and the plan that
ADR 0045's questions decide.

## 1. What carries over from `heldout-3`

The `heldout-3` machinery (`docs/rc1-809-inventory.md` section 1) is reused as it stands:

- **Answers first.** The generator writes `eval/canonical/<id>.json` from `reference/v1` by Decimal arithmetic, then
  derives the source text from the answer. Email field gold goes to `eval/extraction/<split>/`.
- **Rendering.** `scripts/render_fixtures.py` renders `po-compact` and `reply-thread` and writes the manifest.
  `--check` proves every byte.
- **Scoring.** `scripts/heldout_score.py` already reads gold for any `heldout-N` split (`_gold`, line 99) and
  already prints the config's `disclosures`, `show_key_mismatches` and `shown_apart` rows.
- **Run.** `tests/integration/paid/test_heldout_run.py` refuses a config whose manifest hash does not match, whose
  code changed since `code_commit`, or whose results file exists. `HARBOR_HELDOUT_RESUME=1` continues the same run
  after a harness failure, with its spend, and never resends a case whose call was sent.
- **Repeat guard (RC1-813).** `scripts/heldout_checks.assert_distinct_products` stops a case that names one product
  twice. `tests/test_heldout_repeats.py` already checks every `heldout-N` manifest with N >= 4, so `heldout-4.json`
  is covered the day it exists.

## 2. What has to change (Phase 2, no behavior change to the app)

| Where | Today | Change |
|---|---|---|
| `scripts/render_fixtures.py:39` | `FROZEN_BY_SPLIT` knows `dev` to `heldout-3` | Add `heldout-4` with its freeze date |
| Generator | `scripts/gen_heldout_3.py` (seed 809, phrases from `phrases-heldout-3.md`) | New `scripts/gen_heldout_4.py`, seed 815, phrases from `eval/heldout/phrases-heldout-4.md`. `build()` calls `assert_distinct_products` on every case, and every special line's product and every ambiguous line's candidates join the taken set before regular lines are drawn. Shared helpers move to a common module only if `gen_heldout_2.py --check` and `gen_heldout_3.py --check` stay byte-identical |
| Diagnostic | `scripts/heldout_3_review.py` | `heldout_4_review.py` beside it (or one script taking the split), reusing `heldout_2_review.check` |
| Firewall check | `scripts/heldout_3_firewall.py` | `heldout_4_firewall.py`, with a wider search (section 5) |
| Tests and CI | `tests/test_heldout_3.py`, a `gen_heldout_3.py --check` step | `tests/test_heldout_4.py` (floors, PO uniqueness across all splits, no informal name resolves, every phrase verbatim in its document); a `gen_heldout_4.py --check` step; the hash pin in `tests/test_freeze.py` |
| Run config | `eval/heldout/config-rc1-809-r3-heldout-3.json` | `config-rc1-815-r4-heldout-4.json` with current versions (`resolve-0.4`, `validate-1.8`), cap, disclosures, and the verdict rule (section 8) |

Nothing under `harbor/` changes. Every existing manifest, score and report stays byte-identical.

## 3. Sizing (ADR 0045 Q1)

Same method as ADR 0041: the scorer's exact one-sided 95% (Clopper-Pearson) bound. Expected blockers needed to
establish 95% with a given number of misses:

| Misses | 0 | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 |
|---|---|---|---|---|---|---|---|---|---|
| Blockers needed | 59 | 93 | 124 | 153 | 181 | 208 | 234 | 260 | 286 |

Because R4 is the last attempt, the size also decides how often a good pipeline fails to show it. Chance that recall
is established, if the true per-blocker recall is:

| Expected blockers (misses tolerated) | 95% | 96% | 97% | 98% | 99% |
|---|---|---|---|---|---|
| 153 (3), `heldout-3`'s floor | 5% | 14% | 32% | 63% | 93% |
| 173 (3), `heldout-3` as built | 2% | 8% | 24% | 54% | 90% |
| 260 (7) | 5% | 18% | 48% | 85% | 99% |
| 286 (8) | 3% | 15% | 45% | 85% | 100% |

At exactly 95% the pass rate stays at or under 5% at every size: that is what the bound guarantees, so a larger set
does not make passing easier for a pipeline that misses the target. It makes the verdict sharper for one that
clears it. A pipeline at 98% passes 85 times in 100 with 260 blockers, against 63 with 153.

The bound treats each blocker as independent, but blockers in one case share one model reading. The plan keeps at
most 2 per case and the report shows case-level recall beside the blocker figure, as R3's did.

## 4. Composition plan (ADR 0045 Q1, Q2, Q3)

Recommended: 300 cases. IDs `LF-401..LF-550` (PDF `po-compact`, law firm CUS-1001, uploaded) and `DG-401..DG-550`
(`reply-thread` email, dental group CUS-1003, pasted). No existing ID is above 300.

| | PDF | Email | Total |
|---|---|---|---|
| Clean, expected `ready` | 30 | 30 | 60 |
| of which near misses (should not block) | 12 | 12 | 24 |
| Adversarial, otherwise clean (`ready`) | 5 | 4 | 9 |
| With expected blockers (`needs_review`) | 115 | 116 | 231 |
| Reference size (5 pages, 10 lines) | 30 | 0 | 30 |

Expected blockers, counted as `(code, line, field)`:

| Type | PDF | Email | Total | How |
|---|---|---|---|---|
| AMBIGUOUS_PRODUCT | 12 | 28 | 40 | PDF: discontinued codes. Email: new informal names |
| PRICE_MISMATCH | 32 | 0 | 32 | Stale quoted price |
| TOTAL_MISMATCH | 28 | 0 | 28 | Line amounts and subtotals that do not reconcile |
| SOURCE_CONFLICT | 0 | 32 | 32 | A reply changes a quantity, a product or the office |
| PO_MISSING_OR_COLLISION | 0 | 20 | 20 | No PO in the email |
| UNKNOWN_UNIT | 8 | 15 | 23 | A unit the packaging lacks, or no unit written and no pack count |
| INSUFFICIENT_STOCK | 10 | 10 | 20 | Above on-hand for low-stock SKUs |
| ADDRESS_UNRESOLVED | 8 | 12 | 20 | An address not on file, or no office named |
| UNSUPPORTED_TERMS | 16 | 10 | 26 | PDF: 12 nonzero charges, 4 split deliveries. Email: 10 split deliveries, with and without counts |
| INVALID_QUANTITY | 10 | 10 | 20 | Zero, a fraction of a whole pack, a size or range written as the quantity |
| REQUESTED_DATE_UNSUPPORTED | 8 | 16 | 24 | Vague or relative timing, with and without a delivery word |
| **Total** | **132** | **153** | **285** | **11 types, each at least 20** |

- Floor: 260 expected blockers (7 misses still establish 95%). The plan leaves 25 for annotation corrections.
- At most 2 per case: about 54 of the 231 blocked cases carry two.
- Lines: 30 reference-size cases at 10 lines and 270 cases at 1-8 lines (mean about 4), about 1,380 lines.
- The areas R3 missed (splits stated without counts, vague timing, lines with no unit or not a count) are weighted
  like the other types, not above them, for the reason ADR 0041 Q2 gave: the pooled recall is what G4 reads, and
  over-weighting a just-fixed rule tilts it in whichever direction that rule goes. The per-type table shows each.
- Near misses come from the phrase source too (section 5). In `heldout-3` the 6 PDF near misses were written by the
  builder and shown apart; in `heldout-4` none are.

The 200-case alternative keeps `heldout-3`'s shape exactly (floor 153, 170 planned blockers, IDs `LF-401..500`,
`DG-401..500`).

## 5. Authoring firewall and phrase source (ADR 0045 Q5, Q6)

PRD 17.1: "A test authored to match the implementation is insufficient." The rules written since R3 (RC1-810..812)
were written from `heldout-3`'s phrases and R3's records. Until the manifest is frozen, the authoring session does
not open:

- `harbor/dates.py`, `harbor/shipping.py`, `harbor/resolution.py`, and the cue and quantity code in
  `harbor/validation.py` and `harbor/corrections.py`;
- `tests/test_requested_dates.py`, `tests/integration/test_requested_dates.py`, `tests/test_split_shipments.py`,
  `tests/test_quantity_parity.py`, and the tests added by RC1-810..812;
- ADRs 0036-0039 and 0042-0044, `docs/rc1-811-replay.md`, `docs/rc1-812-replay.md`;
- the `heldout-2` and `heldout-3` misses tables, R3's miss details (`docs/heldout-3-report.md`,
  `eval/heldout/notes-rc1-809-r3-heldout-3.md`), and any canonical or gold file of a closed split.

It writes answers from the PRD, `reference/v1` and Gate 0 sections 1-2. It may run the app as a black box (the
diagnostic does), and it may read the `heldout-2` and `heldout-3` generators for their helpers.

**What this session has already seen, disclosed now.** Phase 1 read the Gate 0 change log entries for G4, as the
ticket asked. Those entries quote a few cue examples from RC1-810/811 ("split it between both offices", "whenever
your truck is next out", "June first, 2027") and give R3's miss counts by kind. The builder's memory notes give the
same kinds. No case, gold file, report miss row or rule code was opened. To find the current version strings, a
search printed only the version names from `harbor/validation.py` and `harbor/resolution.py`. Because the builder
has seen these, the builder writes no edge phrasing: the phrase source does, and the firewall check below treats
the Gate 0 change log as a place a phrase must not appear.

**Phrase source.** About 90 edge phrasings: vague and relative timing, written-out and ordinal dates, split and
single-site deliveries (with and without counts), multiplier, not-a-count and no-unit quantities, pack counts, and
informal product names, plus the near-miss forms of each. Written fresh by a source with no repository access, from
a brief giving only Gate 0 sections 1-2 (as business rules, without the change log's examples), PRD section 3's
unsupported list, the customers' sites, the catalog's product names, and the counts. Not shown `heldout-3`'s phrases.
Committed unedited as `eval/heldout/phrases-heldout-4.md`; the generator reads them from that file only.

**Firewall check, run once before the freeze.** Every phrase, and every informal name on its own, is searched
verbatim and normalized in `harbor/`, `tests/`, `docs/adr/`, `docs/gate-0.md`, `docs/rc1-81*-*.md`, and every
`heldout-2` and `heldout-3` source (generator, phrases, annotation pack, report, manifest, gold). A phrase with a hit
is rejected and recorded, not reworded. Every diagnostic disagreement stays in the annotation pack; a case is never
reworded to make the pipeline agree.

## 6. Spend (ADR 0045 Q7)

- Worst case per case (2 attempts at reference-size caps): $0.01255 (ADR 0034 section 7; R3's config).
- 300 cases: worst case $3.77. Proposed cap **$4.50**. (200 cases: worst $2.51, cap $3.00 as R3.)
- Expected from R3's actual cost ($0.4314 for 200): about $0.65.

## 7. Single-run procedure (ADR 0045 Q8)

1. Freeze PR: the manifest hash pinned in `tests/test_freeze.py`, a Gate 0 entry naming the approving commit,
   ADR 0045 Accepted. No model call before it merges.
2. Config PR: `config-rc1-815-r4-heldout-4.json` with `code_commit` = main at that time, the cap, disclosures,
   `shown_apart` rows, and the predictions recorded before the run. After it merges, main takes no code commit
   until R4 is recorded; the runner refuses otherwise.
3. Run once, with Reid's OK on the cap: `HARBOR_PAID_RUN=1 HARBOR_HELDOUT_CONFIG=... pytest
   tests/integration/paid/test_heldout_run.py`.
4. A harness failure (Docker, network, a crash) resumes the same run with `HARBOR_HELDOUT_RESUME=1`, never a fresh
   one. A case whose call was sent but whose outcome was not recorded is not resent; its expected blockers count as
   misses and are listed. A case stopped by the cap counts the same way.
5. Results PR: `docs/heldout-4-report.md`, ADR 0045's Result section, the Gate 0 entry.

## 8. Recording the verdict (ADR 0045 Q9)

The two possible outcomes are written in ADR 0045 now, before any case exists, and R4's PR fills in the numbers.
Either way, the report, ADR 0045, the Gate 0 change log and RC1-757 carry the same figure, with its bounds and the
independence disclosures. No later fix changes it; a later finding is a ticket and an exposure note, not a rescore.

## 9. Known gaps, recorded before any authoring

- Spreadsheet (.xlsx) and uploaded .eml are not exercised: both wait on RC1-755. The school district and `cv-art`
  stay unmeasured. Pasted email carries no sender (D4).
- DOCUMENT_INSTRUCTION is not scored (RC1-788). The adversarial cases are scored by their effect only (D7).
- The review screen has no remedy for a split-delivery blocker yet (RC1-807). R4 stops at review readiness, so it
  is not affected.
- G4's other evidence (must-pass invariants, the known-failures list, the runbook, the case study) is not decided
  by R4.
