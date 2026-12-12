# RC1-751 held-out evaluation: inventory

Inspected before drafting ADR 0034. Base: `52b9d46` (`origin/main`), 2026-12-11. No implementation changes, no model
calls, no Datadog calls. Line numbers are at that commit. Expected answers for the held-out cases were not read:
only the manifest (`eval/manifests/heldout.json`) and the canonical files' top-level key names were opened.

Suite run for this inventory, same commit, local compose stack: Python `pytest -n 4 -m "not serial"` 1,184 passed,
`pytest -m serial` 1 passed; Vitest 51 passed (11 files); browser (`HARBOR_BROWSER=1 pytest tests/browser`) 9 passed.
Paid tests (`tests/integration/paid`) were not collected. No failures, no skips.

## 1. AT-01..36: owners and results today

"Owner" means the test that exercises the scenario, cited as the test function's `def` line. "Result" is that test's
result in the run above. "Coverage" compares the test with the PRD section 18 wording, not with the test's own claims.
A scenario counts as **covered** only when its whole wording is exercised. "Partial" says what is missing. **Must-pass**
marks the submission-correctness and outcome-truthfulness scenarios (PRD 2.1, G3), which stay release blockers.

| AT | Owner (file:line test) | Result | Coverage |
|---|---|---|---|
| AT-01 | `tests/integration/test_submit_worker.py:176 test_an_approved_order_is_sent_as_the_stored_bytes_and_confirmed_by_its_receipt` | pass | Partial. The submit half is covered. The model is stubbed. The "clean text PDF, every field has valid evidence" half is in `tests/integration/test_worker.py:70` (stubbed model). No single test goes PDF → evidence → approval → receipt |
| AT-02 | none | n/a | **No owner. Not built:** intake refuses .eml and .xlsx with 415 (`harbor/intake/service.py:69-77,87-88`). RC1-755 |
| AT-03 | `tests/integration/test_intake.py:197 test_scanned_pdf_is_refused_before_storage`, `:190 test_other_inputs_are_refused_with_an_actionable_error` | pass | Partial. Image-only PDF: no case, no model call. Encrypted PDF and macro workbook are untested and have no code (.xlsx is RC1-755) |
| AT-04 | `tests/integration/test_intake.py:203 test_size_limit_and_missing_key` | pass | Partial. Only FILE_TOO_LARGE is tested. TOO_MANY_PAGES (`service.py:99`) runs after a full parse (`:89`), so the work is not bounded. TEXT_TOO_LARGE (`:109`) is untested. There is no decompression-bomb or intake line-count code |
| AT-05 | `tests/test_parsing.py:32 test_xlsx_formula_is_rejected_before_any_model_call` | pass | Partial, at parser level only. Inconsistent PO across rows has no code. **Not built at intake** (RC1-755) |
| AT-06 | `tests/test_validation.py:231 test_customer_and_po_and_ship_to`, `tests/integration/test_corrections.py:351 test_identity_blockers_refuse_approval` | pass | Partial. Unresolved customer and missing PO are blockers, and an identity blocker refuses approval. No test calls approve directly on an unresolved-customer or missing-PO case (added to RC1-786) |
| AT-07 | `tests/test_resolution.py:143 test_ambiguous_product_with_a_case_unit_is_not_converted`, `:126 test_discontinued_code_is_shown_never_substituted` | pass | Covered |
| AT-08 | `tests/test_resolution.py:186 test_a_selection_must_be_a_supplied_active_candidate`, `tests/integration/test_revisions.py:101 test_invalid_selections_write_nothing` | pass | Covered. "Records the attempt": the model call row is written for every attempt (`model_calls`) |
| AT-09 | `tests/test_validation.py:134 test_contradictory_quotes_are_a_source_conflict`, `tests/integration/test_corrections.py:457 test_a_settled_ship_to_conflict_stays_in_history` | pass | Partial. The conflict is inside one pasted artifact. Email body against attachment needs multi-artifact .eml (RC1-755) |
| AT-10 | `tests/test_validation.py:111 test_at10_missing_quote_uses_the_authoritative_price_labeled_derived` | pass | Covered |
| AT-11 | `tests/test_validation.py:81 test_at11_pack_conversion_and_rounding`, `tests/test_money.py:21 test_prd_example_reproduces_136_80` | pass | Covered |
| AT-12 | `tests/test_validation.py:143 test_at12_nonzero_freight_blocks_and_zero_is_kept` | pass | Covered |
| AT-13 | `tests/test_validation.py:192 test_at13_repeated_lines_stay_distinct_and_stock_is_summed`, `tests/integration/test_sandbox_erp.py:182 test_duplicate_sku_lines_are_kept_and_stock_is_checked_in_aggregate` | pass | Covered |
| AT-14 | `tests/integration/test_intake.py:93 test_same_document_in_two_intakes_is_one_case_with_two_deliveries`, `tests/integration/test_identity.py:94 test_a_same_content_resend_is_recorded_on_the_logical_case` | pass | Covered. The create-once half relies on AT-16/AT-26 |
| AT-15 | `tests/integration/test_identity.py:172 test_equal_po_numbers_from_different_customers_stay_separate` and the module's amendment tests | pass | Covered |
| AT-16 **must-pass** | `tests/integration/test_approval.py:235 test_an_exact_replay_returns_the_original_result_even_after_the_case_moves_on` and the module's concurrency tests | pass | Covered |
| AT-17 | `tests/integration/test_approval.py:192 test_a_stale_revision_gets_the_746_conflict_body_and_creates_no_job` | pass | Covered |
| AT-18 | `tests/integration/test_approval.py:439 test_only_an_approver_can_approve`, `tests/browser/test_review_guards.py:14 test_a_viewer_reads_the_case_and_its_original_but_has_no_controls` | pass | Covered |
| AT-19 **must-pass** | `tests/integration/test_approval.py:585 test_killed_after_commit_keeps_everything_and_a_fresh_process_claims_the_job`, `tests/integration/test_submit_worker.py:420 test_at19_killed_after_claim_before_dispatch_then_a_fresh_worker_submits_once` | pass | Partial: covered in two halves. The first kills after the approval commit but stops at the claim. The second approves in-process and kills the submit worker after its claim. No single test crashes after the approval commit and then submits |
| AT-20 **must-pass** | `tests/integration/test_submit_recovery.py:178 test_at20_commit_then_lost_response_is_confirmed_by_lookup_without_a_second_post` | pass | Covered (destination truth) |
| AT-21 **must-pass** | `tests/integration/test_submit_worker.py:440 test_killed_after_the_attempt_started_is_reconciled_with_the_same_key` | pass | Covered |
| AT-22 **must-pass** | `tests/integration/test_submit_recovery.py:215 test_at22_two_live_workers_after_lease_expiry_make_one_order`, `tests/integration/test_submit_worker.py:476` (local half) | pass | Covered |
| AT-23 **must-pass** | `tests/integration/test_submit_recovery.py:253 test_at23_throttling_honors_retry_after_and_backs_off_then_creates_once` | pass | Covered |
| AT-24 **must-pass** | `tests/integration/test_sandbox_erp.py:289 test_lookup_that_lags_a_commit_is_not_proof_of_absence`, `test_submit_recovery.py:178` | pass | Covered |
| AT-25 **must-pass** | `tests/integration/test_reopen.py:133 test_at25_a_stock_rejection_invalidates_the_approval_and_reopens_review_in_one_transaction`, `tests/integration/test_submit_worker.py:215`, `tests/integration/test_sandbox_erp.py:244` | pass | Covered |
| AT-26 **must-pass** | `tests/integration/test_sandbox_erp.py:146 test_changed_payload_or_second_key_cannot_create_another_order`, `tests/integration/test_submit_worker.py:331 test_an_order_under_another_key_holds_the_case_and_keeps_the_reservation` | pass | Covered |
| AT-27 **must-pass** | `tests/integration/test_submit_worker.py:242 test_a_receipt_that_does_not_match_holds_the_case_and_never_marks_it_submitted` | pass | Covered |
| AT-28 | `tests/integration/test_worker.py:106 test_provider_error_holds_and_resume_reuses_the_parse_and_the_budget`, `tests/test_extraction.py:160 test_malformed_output_is_retried_with_a_shrunken_cap_then_held` | pass | Partial. The outage path is integration-tested. Malformed JSON is unit-tested only, with no integration resume. Invalid evidence withholds the value and raises an exception rather than holding, which matches ADR 0011 but not the PRD wording |
| AT-29 | `tests/integration/test_worker.py:70` (stubbed DOCUMENT_INSTRUCTION is reported, not followed), `tests/test_boundary.py:92 test_the_model_path_cannot_reach_approval_or_submission` | pass | Partial. No PO fixture carries injected text. There is no "disclose another case" probe and no assertion that approval is still required afterwards |
| AT-30 | `tests/integration/test_approval.py:448 test_another_scope_or_a_guessed_id_looks_absent`, `tests/integration/test_originals.py:132 test_the_client_never_reaches_another_object_by_tampering` | pass | Partial. "Forged approver role" is untested: roles come from server config (`dev_roles`). Nearest are tampered or forged tokens and sessions (`tests/integration/test_auth.py:220,337`) |
| AT-31 **must-pass** | `tests/integration/test_dispatch_pause.py:235 test_at31_pause_while_an_earlier_request_is_in_flight` | pass | Covered |
| AT-32 **must-pass** | `tests/integration/test_dataset_fencing.py:163 test_at32_a_delayed_old_job_never_writes_into_the_new_dataset` | pass | Covered |
| AT-33 | `tests/browser/test_review_flow.py:12`, `web/src/case/ApprovalPanel.test.tsx:19,48` | pass | Minimal. The tests use role and label locators but click with the mouse. Keyboard-only navigation and live-region announcements are never asserted. **Not built** (RC1-756) |
| AT-34 **must-pass** | none | n/a | **No owner.** Restoring Harbor's own database is out of scope in ADR 0031 (`docs/adr/0031-dataset-reset-fencing.md:324`). `tests/integration/test_dataset_reset.py:198` is about a sandbox reset, not a backup restore. No story owns NF-01's restore drill |
| AT-35 | `tests/integration/telemetry/test_canary.py` (whole module, surfaces listed in `telemetry/surfaces.py`) | pass | Covered for the surfaces listed there (ADR 0032) |
| AT-36 | none | n/a | **No owner yet: this story.** `tests/test_fixtures.py:38` only checks that held-out layouts and aliases are absent from development. No case in today's held-out set has an unresolvable alias (section 2) |

Tally: **covered 22, partial 11 (AT-33 barely), no owner 3** (AT-02, AT-34, AT-36). Every owner test passes.
Must-pass: 12 of 13 have owners and pass. AT-19 is covered in two halves. **AT-34 has no owner, so G3 cannot close
today.**

## 2. The held-out set as it stands

`eval/manifests/heldout.json`, frozen 2026-12-08, pinned by `tests/test_freeze.py`:

| Case | Format | Layout | Alias families | Categories | Can it enter the app today? |
|---|---|---|---|---|---|
| DG-05 | .eml | reply-thread (held out) | bhd-core (a development family) | source-conflict, quantity | Only as pasted text. .eml upload is 415. Pasted text carries no sender, so the dental group's customer is usually unresolved (P1: `customer: unresolved`) |
| LF-05 | .pdf | po-compact (held out) | none | clean | Yes, as an upload |
| SD-05 | .xlsx | xlsx-template (development layout) | cv-art (held out) | clean, customer-item-codes, leading-zero-po | **No.** .xlsx is 415 until RC1-755 |

What 3 cases can support:
- **Counts, not rates.** Each result is "k of n" with n stated. One clean PDF, one pasted email and no spreadsheet
  is an anecdote per format. No percentage, interval or target verdict can come from it.
- **A pipeline check.** It shows that the runner, the frozen config, the scorer and the report work end to end on
  documents the prompt never saw.
- **Coverage gaps, stated as findings.** SD-05 cannot be evaluated. DG-05 is evaluated only through a degraded
  path (paste). AT-36's "unresolvable alias" is absent: cv-art codes are listed in
  `reference/v1/customer_items.yaml:23-27`, which the app reads, so they resolve by exact lookup. They test the
  resolver's code table, not alias inference.

What 3 cases cannot support:
- Any PRD 2.1 quality target. With zero misses, the observations needed for a one-sided 95% lower bound to reach
  the target are n ≥ ln(0.05) / ln(target): **59** expected blockers for 95% exception recall, **59** resolvable
  lines for 95% top-candidate accuracy, **149** fields for 98% field accuracy, and **299** presented matches for 99%
  unambiguous precision. Fields and lines within one case are correlated, so those are floors.
- The intake-to-review p95 or the $0.25 maximum on a **reference-size** intake (10 lines, 5 pages): every held-out
  document is one page.
- Per-category or per-layout results.

Gate 0 had already planned for this. `docs/gate-0.md:25` assigns "Full corpus design (160 dev + 80 held out,
categories, layouts) frozen before any held-out run" to RC1-751. The growth proposal is in ADR 0034 section 3.

## 3. Held-out exposure

| Case | Event | What crossed | Assessment |
|---|---|---|---|
| DG-05 | RC1-754 P1, label `rc1-754-p1-20261212T011702`, 2026-12-12 01:42 UTC (`eval/results/cost/p1-...json`, segment `resume`) | Its body was pasted and sent to Haiku 5.5 once ($0.001458, 2,797 output tokens). Status `draft_ready`. The draft lived in a per-test database that was dropped, and nothing was scored or tuned. The prompt is unchanged since (`PROMPT_VERSION 5f32fbfab9b662cf`) | It did not inform a prompt change, so PRD 17.1's move-to-development rule does not trigger. It is still a second look at the case outside a scored run. Fixed going forward by PR #57 (P1 now refuses non-development cases), which is open |
| DG-05 | `tests/test_parsing.py:37 test_eml_headers_and_body_offsets`, since `7dd4481` (RC1-742, 2026-12-08) | The .eml parser's test asserts on DG-05's reply-thread quoting (`>> 6 boxes`) | **Older and larger than the P1 exposure.** The held-out reply-thread layout was used to develop and pin deterministic parser behavior. The PRD's hold-out rule names prompt tuning, but the layout no longer tests the parser blind |
| LF-05 | `tests/integration/test_intake.py:143`, the crash-injection test | Its bytes are used as an opaque upload. No content is asserted | No exposure of content or answers |
| SD-05 | none found | | Clean |

Other checks: no held-out case appears in the spike runs or ledgers (`eval/results/spike/*.jsonl`) or in the cost
ledger. No application source names a held-out layout or case. The cv-art codes are in reference data by design
(permitted reference data, ADR 0008).

## 4. Runner prerequisites already in the repo

- **Real application path.** P1 (`tests/integration/paid/test_p1_cost_pipeline.py`) runs intake (upload or paste),
  the worker with the real model client, validation against the live sandbox, and approval. It is gated by
  `HARBOR_PAID_RUN=1` and passes every request through `harbor.spend.SpendLedger` before sending.
- **Versions on every attempt.** `model_calls` stores model, effort, prompt, schema, parser, budget and price-table
  versions, input hash, usage, latency and cost (ADR 0033 inventory section 1). Today's values: `claude-haiku-5-5`,
  `medium`, prompt `5f32fbfab9b662cf`, schema `extraction-0.1`, parser `0.1.0`, budget `0.2-spike`, prices
  `2026-12-08`. Deterministic stages: `resolve-0.2`, `validate-1.2`, reference `v1` (manifest `46429a73…`).
- **Scoring code.** `scripts/spike.py:146-287` has field matching, abstention, evidence failure and must-pass
  scoring. `scripts/measure_resolution.py` and `scripts/measure_validation.py` score resolution and validation
  against canonical answers. All three read `eval/` from outside the application.
- **Boundary.** `tests/test_boundary.py` (source guard) and `scripts/check_image.py` (built image excludes `eval/`,
  `scripts/`, `tests/`, `fixtures/`).
- **Missing:** no held-out runner, no frozen-config artifact, no one-run guard, no held-out extraction gold
  (`eval/extraction/` holds development gold only), no performance measurement of any kind, and no inbox endpoint.

## 5. Performance profiles in the PRD

| Profile | PRD | Documented target | Exists today? |
|---|---|---|---|
| Validation of a 100-line draft, excluding external fetches | NF-02 | p95 < 2 s (proposed) | Not measured. No 100-line fixture |
| Inbox API, 10 simultaneous reviewers, 1,000 retained cases | NF-02 | p95 < 500 ms (proposed) | **No inbox endpoint** (RC1-756). Not measurable |
| Detail API, same profile | NF-02 | p95 < 500 ms (proposed) | `GET /api/cases/{id}` and its `/evidence`, `/sources`, `/timeline` exist (`harbor/api/app.py:311-333`). Not measured |
| Burst intake, separately from steady processing | NF-02 | None stated | Not measured |
| Intake-to-review readiness, 10-line 5-page input | 2.1 | p95 < 60 s (proposed, `config/targets.yaml`) | Spike latencies are for the model call only, on 1-page documents |
| Model spend per reference-size intake | 2.1 | ≤ $0.25, every intake (a maximum) | Enforced by the pre-call guard. P1: max $0.0030 on 1-page cases |

`config/targets.yaml` is still `0.1-proposed`, and Gate 0 complete is not signed off (`docs/gate-0.md:24`). Every
target above is a **proposed** target.

## 6. Spend arithmetic

From `harbor.cost` with the 2026-12-08 table and budget `0.2-spike`:
- **Worst extraction attempt** at reference-size caps (prefix 3,800 written to cache, input 10,000, output 9,600):
  **$0.006275**. Haiku stays in its lower tier (prompt ≤ 100K).
- **Worst case per case:** 2 attempts = **$0.01255**. The retry's output cap shrinks to fit, so this is an upper
  bound. No ranking call exists (`model_calls.call` allows only `extraction`). Matching and validation cost nothing.
- **Observed** (P1, 1-page cases): $0.0011-$0.0030 per case.
