# 33. Cost per intake in Datadog

Status: Accepted (RC1-754, revision 2; accepted by Reid 2026-12-11). Implemented in PR #55 (9c92d56); Datadog
objects in tpm-automation-platform PR #133 (ecb63e2). Inventory: `docs/rc1-754-inventory.md`. Open: the metric
tag configuration is not yet exported (Datadog's GET answers 404). Follow-up: RC1-782 (ddtrace evaluation).

Revision 2 records Reid's review decisions (2026-12-11), listed in full under "Decided in review" at the end:
Q1-Q3 as recommended, and paid run P1 approved at a $0.50 cap. It also records four things the build settled:
- Spans carry tokens only, never our cost (section 2), so Datadog's cost estimate is its own;
- a second outbox row for a case is ignored and logged, rather than failing the outcome transaction (section 4);
- `format` has a fifth value, `other` (section 3);
- the metrics live under `order_intake.*`, not `harbor.*`. Datadog treats `harbor.*` as an integration namespace
  (the Harbor registry integration) and refused a tag configuration on it ("metric is an integration metric").
  The first spike replay's points went out under the old name, tagged `service:dry-run`, and are ignored.

## Context

PRD 2.1, 14 and 16, EX-07, NF-06 and AT-35 ask for two things:
- an operator can see what each intake and each confirmed order costs in model spend;
- an operator is alerted when an intake goes over budget.

The app already records every call's cost exactly: `model_calls`, priced by `harbor/cost.py` from a versioned
price table. The guard (ADR 0009) makes overspending a reference-size intake impossible by construction. So
Datadog adds visibility and a defect alarm. It does not add control, and it must never become a dependency.

Facts from the inventory that the design rests on:
- There is only one call kind, extraction. Ranking is reserved but not built (G1).
- There is one extraction job per case. Resumes reuse it, so every model call for a case hangs off one `case_id`.
- The estate's default LLM Obs setup auto-patches anthropic and would record the prompt and completion. That
  breaks ADR 0032.
- `datadog_sync` cannot create objects.
- `ml_obs.span.llm.total.cost` is in nanodollars and carries unit metadata.

## Decision

### 1. Datadog mirrors the record; the app does not depend on Datadog
- **The app's record is the source of truth.**
  - Every number sent to Datadog is read from `model_calls` / `case_spend` after the transaction that wrote it
    commits.
  - Nothing reads a value back from Datadog into the app.
  - A disagreement is written up (section 7), never corrected in the app.
- **The outbox is in the database.**
  - The outcome transaction in `worker.process` inserts one `cost_emissions` row: case id, the cost per intake
    as the KPI query computes it, its tags, and the size inputs.
  - It is written whether or not Datadog is configured. It is the app's record of what the KPI was when the case's
    model spend became final.
  - It is append-only, like the other evidence tables.
- **Sending happens after commit, off the job path.**
  - A sender drains unsent `cost_emissions` and the case's settled `model_calls` into spans and metric points.
  - It runs in a daemon thread in the worker with a bounded queue (dropped when full), one HTTP attempt per batch
    and a 2 s timeout.
  - Each send's result (sent, failed with its HTTP status or exception class, or disabled) is appended to
    `cost_emission_sends`.
  - A failure is logged by code and id only.
  - Nothing raises into `process`, holds a lock, or waits on the network inside a transaction.
- **It is off by default.** No `DD_API_KEY` means a no-op writer. The outbox rows are still written and the send
  is recorded as `disabled`. Tests run with the key absent unless a test installs a fake writer. That is the only
  path to a send in tests.
- **Resending.** `python -m harbor.cost_telemetry flush` sends rows with no `sent` record.
  - This gives at-least-once delivery for a crash between commit and send.
  - A duplicate is possible only if a send succeeded and its record was lost. The reconciliation counts points per
    case and reports any duplicate.
  - A duplicate cannot cause a false alarm, because the monitor reads `max`, not `sum`.
- **The proof (Phase 2 tests):**
  - A writer that raises, a writer that hangs past the timeout, and a 500 from a fake intake each leave the
    outcome, the job, the case state, `model_calls`, `case_spend` and the KPI query byte-for-byte identical to
    the same scenario with `DD_API_KEY` unset.

### 2. LLM Observability spans, `ml_app:order-intake`
**Mechanism: hand-built spans posted with `httpx`, not ddtrace auto-patching.**
- The anthropic integration records prompts and completions. Turning that off still leaves a tracer that could
  pick up a new integration, and a background writer the canary suite cannot see.
- With hand-built spans, every byte sent to Datadog passes through one `Writer.send(kind, payload)` function. A
  test can capture it whole.
- The cost is that we diverge from the estate's ddtrace helpers. This follows the precedent of the concert
  workflow and `pr_agent.review.cost_usd`, which are also posted by hand.

**What is sent.** One trace per emitted case, with these spans:

| Span | Kind | Content |
|---|---|---|
| `intake.extraction` | workflow (root) | No input or output. Duration from the first `created_at` to the last `settled_at` of the case's calls |
| `extraction.attempt` | llm, one per `model_calls` row with `result <> 'not_sent'` | `model_name`, `model_provider: anthropic`. Metrics `input_tokens`, `output_tokens`, `total_tokens`, `cache_read_input_tokens`, `cache_write_input_tokens`. No `input`, `output` or `metadata` text |

**Trace-level tags (indexed):**
- `version:<package version>` (required; inventory section 4), `env`, `service:order-intake-desk`.
- `run_outcome`, `run_format`, `run_size_band`, `run_attempt_count`, with the same values as the metric tags in
  section 3.

**Span tags.** Span tags are free; metric tags are billed.
- `case_id` (a UUID) and `model_call_id`, to join a span to its row.
- `attempt`, `result`, `stop_reason`, `effort`, `price_table_version`, `budget_version`, `billing_unknown`,
  `customer` (reference id).

**Special rows:**
- **A billing-unknown call** is sent as an llm span with **no token metrics** and `billing_unknown:true`, because
  there are no tokens to report. Datadog will price it at $0 while the app charges its worst case. That difference
  is an expected reconciliation category (section 7).
- **A reserved-but-unsettled row** is never sent as a span: there is nothing measured to send. The app counts it at
  worst case, and the reconciliation lists it.

**No cost is sent on a span.**
- A span may carry `estimated_cost_usd`, and when it does, Datadog reports that value as
  `ml_obs.span.llm.total.cost`. The Program Copilot verification showed this (tpm-automation-platform
  `docs/delivery/program-copilot-datadog.md`).
- If we sent our cost, the reconciliation would compare the app with itself. So spans carry tokens and the model
  name only, and Datadog prices them from its own list.

**Every value is allow-listed:**
- ids, codes, versions, enums and integers;
- `stop_reason` and `result` from closed sets;
- `detail` is **never** sent.

The Phase 2 canary scenarios prove this (section 8).

### 3. The distribution metric `order_intake.intake.cost_usd`
- **One point per intake**, valued in **USD** (a float from the exact `Decimal`). Posted to
  `/api/v1/distribution_points`, the `pr_agent` precedent.
- **No unit metadata is set.** Widgets pin `custom_unit_label` "$" anyway, so a later vendor change cannot rescale
  them (RC1-405).

| Tag | Allowed values | Cardinality |
|---|---|---|
| `format` | `pdf`, `paste`, `xlsx`, `eml`, `other`. Intake accepts `pdf` and `paste` today; `xlsx` and `eml` are the parsers' remaining types; `other` is any upload type the map does not know | 5 |
| `customer` | A `CUS-####` id **present in the reference directory**; `unresolved` (draft with no resolved customer); `none` (no draft). Never a name, account number or document text. Anything else maps to `unresolved` | directory size + 2 (6 today) |
| `model` | The model ids in `config/model_budget.yaml`; `mixed` if a case used two; `none` if no call was sent | 4 |
| `attempt_count` | Calls sent for the case: `0`, `1`, `2`, `3_plus` | 4 |
| `outcome` | `draft`, `over_budget`, `refused`, `needs_manual` (the model-final extraction outcomes, section 4) | 4 |
| `size_band` | `reference` (pages ≤ 5 and extracted lines ≤ 10, `reference_intake` in `model_budget.yaml`); `scaled` otherwise | 2 |
| `env` | `prod`, `dev` | 2 |

- **What is left off the metric:**
  - `version`, because it would multiply series every release. It stays on spans.
  - `case_id`, because it is unbounded. It is on spans.
  - `dataset_epoch`, because cost per intake does not depend on the epoch.
- **Theoretical ceiling:** 5 × 6 × 4 × 4 × 4 × 2 × 2 = 7,680 combinations. In practice there are about 10-30 active
  ones: two formats, four customers, one model, and almost always one attempt and `draft`.
- **Billing.** Custom metrics bill on the monthly average of active series (inventory: $0.0181 per series-month on
  this account). A distribution is 5 series per combination, plus 5 more with percentiles.
- **Percentiles** are enabled through the tag configuration API. They are needed for p50 and p95.
  - At 30 active combinations, the steady-state worst case is 30 × 10 × $0.0181 = $5.43 a month. At demo traffic
    it is near zero.
  - The percentile switch and the tag set are recorded in `datadog/metrics/order_intake.intake.cost_usd.json`, a new
    file in `datadog/`, with a `diff` check added (section 6).

**`size_band` vs the guard's cap (G2).**
- The band uses the PRD definition: pages, and lines from the draft.
- The guard caps by pages only. So a 1-page, 40-line order is `scaled` but was held to $0.25. That is stricter,
  not looser, so it cannot hide an overspend from the monitor.
- Changing the guard is out of scope here.

### 4. When cost per intake is emitted, and counting a resumed case once
- **It is emitted at the case's model-final extraction outcome:** `draft`, `over_budget`, `refused`, or
  `needs_manual` (`PARSE_FAILED`). This is in the transaction that records the outcome and moves the case:
  `process` for the first three, `_hold_without_result` for `needs_manual`.
- **A `technical_hold` does not emit**, because it is resumable and more spend may follow. When a resume ends in
  one of the four outcomes, the emission sums every call of the case, earlier holds included.
- **`cost_emissions.case_id` is the primary key.** A case is counted once, at the value it had when its spend
  became final.
  - A second insert for the same case is ignored (`ON CONFLICT DO NOTHING`) and logged as
    `COST_EMISSION_EXISTS` with the case id.
  - Telemetry bookkeeping never fails the outcome transaction. No path reaches this today: final outcomes are
    final, and a resume starts only from a hold.
- **Not "when the case closes".** Approval, submission, rejection and reopen spend no model money. Waiting for them
  would delay the point by days and leave never-approved cases out of the distribution.
- **Known blind spot.** A hold that is never resumed, or one past `MAX_RESUMES`, is not in the distribution.
  - Its calls still appear as spans with their tokens.
  - The cost report lists open holds and their spend from the database.
  - If new-evidence runs are built (`model_budget.yaml` `runs:`), spend could follow a final outcome, and this
    section is amended before that lands. Until then, the primary key keeps the first point, and the warning
    makes the second visible instead of double counting.

### 5. Cost per confirmed order: computed in the app
**Decision: the app computes it, and Datadog receives the result as gauges.** We do not divide two Datadog metrics.
- **Why not divide two metrics in Datadog?**
  - Spend happens at extraction, and confirmation happens days later. Over any time window the two counts describe
    different cases.
  - Epochs would mix: a reset leaves old spend and opens a new order count.
  - Datadog cannot see confirmations that came through recovery or conflict resolution unless every one of those
    paths also emits.
- **The definition is inventory section 2, per dataset epoch:**
  - spend = all model spend of the epoch's cases, confirmed or not;
  - orders = the epoch's `submission_intents` in `status = 'confirmed'`.
- **Gauges:** `order_intake.orders.cost_per_confirmed_usd`, `order_intake.orders.confirmed`, `order_intake.orders.model_spend_usd`.
  - Tagged `dataset_epoch` and `env`. A reset adds one series; there have been a handful.
  - The sender recomputes and posts them after each cost emission and on `flush`.
  - With zero confirmed orders the cost gauge is not sent; the other two are.
- **The confirmation paths are left alone.** The gauges lag a confirmation until the next emission or flush. That is
  acceptable for a KPI, and it keeps telemetry out of the submit worker.

### 6. The dashboard and the monitor
Objects are created with `python -m kpi.order_intake_assets plan|apply`, the `copilot_assets` pattern: plan by
default, apply creates only what is missing by name. They are then added to `manifest.json`, pulled, and checked
with `diff` until clean.

**Dashboard "Order intake: cost per intake":**
- **Reference-size headline.** p50, p95 and max of `order_intake.intake.cost_usd{size_band:reference,env:prod}` over 7 days.
  - Each is shown next to the 7-day count.
  - When the count is below 20, each shows "insufficient sample (<20)". This is `monitoring.min_sample` in
    `model_budget.yaml`.
  - A $0.25 ceiling marker is drawn.
- **Breakdowns.** Cost per intake by `outcome`, `model`, `format` and `customer` (toplists of p95 and count), and by
  `attempt_count`.
- **Cost per confirmed order** for the current epoch, with the confirmed-order count and the spend it divides.
- **Reconciliation pair.**
  - Datadog's estimated cost: `sum:ml_obs.span.llm.total.cost{ml_app:order-intake}` / 1e9, unit pinned.
  - Beside it, the app's sum of `order_intake.intake.cost_usd`.
  - A note explains that the two differ by billing-unknown and unsettled rows (section 7).
- **Guard health.** A count of `billing_unknown:true` spans, and the monitor's status.
- **Every cost widget** pins `custom_unit_label` "$". No widget lets Datadog autoscale a cost.

**Monitor "Order intake: reference-size intake over $0.25 (guard defect)":**
- Query: `max(last_5m):max:order_intake.intake.cost_usd{size_band:reference,env:prod} > 0.25`.
- No warning threshold. `notify_no_data: false`, because traffic is sparse and silence is normal.
- **"Reference size" is the PRD 2.1 definition:** ≤ 5 pages and ≤ 10 extracted lines.
- **The message says what a firing means:** the pre-call guard let a case spend past its ceiling. That is a
  **defect, not load**. Volume cannot trip it, because the metric is per intake, not a sum.
  - First step: pull the case's `model_calls` rows by the `case_id` on its spans.
- Tagged `service:order-intake-desk`, `kind:cost`, `rc1:754`, `generated:manual`, like the existing cost monitors.

**Not added here (open question Q2):** the spike suggested a tighter efficiency alert. A reference intake costs
about 1% of the ceiling, so a p95 trend alert at, say, $0.01 would catch a prompt or model regression long before
the defect alarm would.

**Before creating anything:**
- Confirm on the account that dashboards, monitors, custom distribution metrics, percentile tag configuration and
  LLM Obs spans are all already in use. They are (inventory section 4); no new product or trial is involved.
- Probe the tag-configuration update path before the create (the seat-wall lesson).
- Read `GET /api/v1/metrics/order_intake.intake.cost_usd` and `GET /api/v1/metrics/ml_obs.span.llm.total.cost` for unit
  metadata before trusting any widget.

### 7. Reconciliation: Datadog's estimate vs the app's record
**What is compared:**
- **(a) Per call, tokens:** LLM Obs span token metrics vs `model_calls.usage`. These must be **exactly equal**: we
  sent them.
- **(b) Per call, cost:** Datadog's own estimate (`ml_obs.span.llm.total.cost`, nanodollars, divided by 1e9 after
  checking the unit metadata) vs `model_calls.cost_usd`.
- **(c) Per case:** the `order_intake.intake.cost_usd` point vs the KPI query, to the dollar-micro (6 decimal places).
  This number is our own, so any difference is a bug.

**Tolerance for (b):**
- Per model per day, the totals agree within max(1%, $0.0001).
- Each call is compared and its difference recorded, not thresholded. Datadog's price list and cache-tier
  handling are its own, and the point is to learn where they differ.

**Expected categories, reported separately rather than netted:**
- billing-unknown calls (Datadog $0, app at worst case);
- unsettled reservations (no span, app at worst case);
- prices Datadog does not know for `claude-haiku-5-5` (no estimate at all);
- cache-write TTL tier differences;
- missing or duplicate points from section 1.

**Where it is written:**
- The `Reconciliation` section of `docs/cost-report.md`, with the comparison script's output: a table per category
  with case ids and amounts.
- A gap beyond tolerance gets its cause, or "unexplained", in the same table.
- **The app's numbers are never adjusted to close a gap.**

**Unit check first:**
- Before any Datadog figure is used, the script reads the metric metadata.
- It fails if `ml_obs.span.llm.total.cost` is not `nanodollar`, or if `order_intake.intake.cost_usd` has any unit
  metadata.
- Unit metadata is display-only and does not affect the raw numbers returned by `/api/v2/query/scalar`. Even so,
  the check makes a vendor change visible instead of silent.

**Where the Datadog data comes from without model spend:**
- Replay the spike's 144 recorded attempts (`eval/results/spike/runs.jsonl`: real usage, real `cost_usd`) through
  the same sender, as spans under `service:dry-run`.
- `service:dry-run` is excluded from every estate cost monitor and SLO.
- Datadog then estimates cost for 144 real token profiles, and (a) and (b) run against the spike's own record.
- That is about 300 spans and about 150 metric points, at no model cost.
- Optional paid run P1 (section 9) adds the live path.

### 8. Telemetry privacy (extends RC1-775)
- **New `Surface` classes in `tests/integration/telemetry/surfaces.py`:**
  - `DatadogSpans` (every span payload: names, metrics, and the input and output fields, which must be absent);
  - `DatadogSpanTags`;
  - `DatadogMetricTags` (metric names, tag keys and values, and the metric points' serialized payloads);
  - `DatadogLogs`.
  - All are `OPERATIONAL`.
  - They are fed by a capturing `Writer` installed in the probe fixture, which captures every payload whole.
- **The sender ships no logs.** `DatadogLogs` exists so that a future log path is checked the day it appears. The
  test asserts it is empty and clean.
- **The canary scenarios run unchanged**, with the capturing writer on, and must stay clean.
  - One added scenario drives the four special rows (billing-unknown, reserved-unsettled, retry, resume) with the
    canary in the document, and asserts every Datadog surface is clean.
- **New columns** (`cost_emissions.*`, `cost_emission_sends.*`) are classified in `telemetry/columns.py` as
  `OPERATIONAL`: ids, codes, numbers and tag enums. The `tags` jsonb holds only the allow-listed values from
  section 3.

### 9. Measuring the levers, and what that costs
Data that already exists is used first. `count_tokens` is free.

| Lever | How | Model spend |
|---|---|---|
| Model (Haiku vs Sonnet) | Spike, measured. Restated in the report with its denominator (36 intakes per cell) | $0 |
| Effort | Spike, measured | $0 |
| Output and thinking share | Recorded usage (92% of Haiku cost). Production share from the new `thinking_tokens` column (below) | $0 |
| Prompt caching on vs off | Counterfactual from recorded usage: warm saves 14%, a never-hit cache costs 4% more (inventory section 3). The production hit rate comes from `model_calls.usage.cache_read_tokens > 0` once there is traffic | $0 |
| Text vs page images (input side) | Render the 4 dev PDFs' pages to PNG and `count_tokens` each request with images instead of text. Input cost delta at the price table | $0 (counting is free) |
| Text vs page images (output and quality) | Needs real calls; not inferable from counts | Paid run P2, optional |
| Retry cap 1 vs 2 | Spike: 1 retry in 144 calls; Haiku 0. Report the observed retry rate and bound the cost at retry rate × worst-case retry. The lever is the hold rate, not cost | $0 |

**Small record additions** that keep later measurement free and the reconciliation exact:
- `model_calls.thinking_tokens integer` (G3).
- `model_calls.billing_unknown boolean NOT NULL DEFAULT false`, replacing the `detail` marker match.
- Both are written at settlement only. The settle-once trigger is unchanged.

**Paid runs, for approval. Each runs through the evaluation spend ledger with the stated cap; a call whose worst
case would cross it is refused before it is sent.**
- **P1, pipeline run (recommended):**
  - The 12 dev cases through the real worker path: intake, worker, outbox, sender to Datadog under
    `service:dry-run`. Haiku 5.5 medium, as configured. 2 repeats: one batch back to back (warm cache) and one
    spaced more than 5 minutes apart (cold cache).
  - Purpose: measure the real cache hit effect, and reconcile Datadog's estimate on live usage objects, not
    replayed ones.
  - Expected about $0.07. **Cap $0.50.**
- **P2, page images (optional):**
  - The 4 dev PDFs as page images instead of text, 3 repeats, Haiku medium.
  - Purpose: the output-side cost and the quality effect of images. Expected about $0.05. **Cap $0.25.**
  - Skip it if the free input-side count already rules images out.

## Consequences
- **Two new tables and two new columns.** `cost_emissions` and `cost_emission_sends`: append-only, migration 0020.
  `model_calls.thinking_tokens` and `model_calls.billing_unknown`. No existing row changes meaning.
- **The worker gains a sender thread.** With `DD_API_KEY` absent it does nothing but record `disabled`.
- **The estate's LLM Obs helpers are not reused.** The order-intake telemetry is a small module with its own payload
  builders, tested against captured payloads, not against Datadog.
- **Datadog will not show** cost for held cases until they finish (section 4), or reservations (section 2).
  Datadog's cost estimate will under-count billing-unknown calls by design. All of these appear in the report from
  the database.
- **tpm-automation-platform gains:** one dashboard, one monitor, one metric tag-config file under `datadog/metrics/`
  with its sync kind, and `kpi/order_intake_assets.py`. They are pushed and diffed clean before that PR merges. The
  drift job goes red until then; it does not page.
- The audit log is not described as complete. RC1-778 and RC1-779 are outstanding, and nothing here depends on it.

## Decided in review (Reid, 2026-12-11)
- **Q1. Mechanism: hand-built `httpx` spans** (section 2), not ddtrace with anthropic patching off.
- **Q2. Efficiency alert: a follow-up story**, not part of RC1-754. Efficiency stays on the dashboard here.
- **Q3. `datadog_sync` gains a `metrics` kind**, so the percentile and tag configuration of
  `order_intake.intake.cost_usd` is drift-checked like every other object.
- **Q4. Paid run P1 is approved at a $0.50 cap. P2 was not approved and is not run.** The image lever is reported
  from the free input-side count only, with its output side marked unmeasured.
