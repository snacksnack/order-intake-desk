# RC1-754 cost per intake: inventory

Inspected before drafting ADR 0033. Base: `aa8d5c3` (order-intake-desk `origin/main`) and `1666512`
(tpm-automation-platform `main`), 2026-12-11. No implementation changes, no Datadog calls, no model calls. The lever
figures in section 3 are recomputed from the spike's recorded token counts (`eval/results/spike/runs.jsonl`) with the
2026-12-08 price table; nothing new was measured. Line numbers are at those commits.

## 1. The cost record today

### `model_calls` (`migrations/0002_extraction.sql:25-53`)
One row per extraction attempt, including attempts the guard refused to send.

| Column | Meaning |
|---|---|
| `case_id`, `job_id`, `fencing_token` | Which case and claim spent it |
| `call` | `CHECK (call IN ('extraction'))` (`:30`). **There is no ranking call.** See gap G1 |
| `state` | `reserved` or `settled`. `CHECK ((state = 'settled') = (cost_usd IS NOT NULL))` (`:52`) |
| `attempt` | 1 or 2 within one job run (`max_attempts: 2`, `config/model_budget.yaml`) |
| `model`, `effort`, `max_tokens` | What was sent. `max_tokens` is the output cap after shrinking |
| `prompt_version`, `schema_version`, `parser_version`, `input_hash` | Versions and the parsed-input hash |
| `budget_version`, `price_table_version` | `0.2-spike` and `2026-12-08` today |
| `counted_prompt_tokens` | From `count_tokens` before sending (`harbor/extraction/extract.py:112`) |
| `worst_case_usd` | Reserved before the call (`extract.py:128`) |
| `cost_usd` | Set once at settlement |
| `usage` (jsonb) | `asdict(Usage)`: `input_tokens`, `cache_write_5m_tokens`, `cache_write_1h_tokens`, `cache_read_tokens`, `output_tokens` (`harbor/worker.py:224`) |
| `latency_s`, `stop_reason`, `result`, `detail` | `result` is `ok`, `malformed`, `refused`, `provider_error` or `not_sent` (`extract.py:51`) |

Rows are settled once and never changed or deleted: trigger `model_calls_settle_once` (`0002_extraction.sql:62-70`).

### How the costs are computed (`harbor/cost.py`)
- **`cost_usd`** = `PriceTable.call_cost` (`cost.py:51-55`). It takes the response's `usage`, maps it with
  `extract._usage` (`extract.py:78-86`), and computes input × input rate + 5-minute cache writes × `cache_write_5m` +
  1-hour writes × `cache_write_1h` + cache reads × `cache_read` + output × output rate, divided by 1M. The result is
  an exact `Decimal`.
  - If the provider does not report the TTL split, every cache write is charged at the 5-minute rate (`extract.py:83-84`).
  - Thinking tokens arrive inside `output_tokens` and are billed at the output rate. The spike confirmed this
    against the Console's billed amount on 2026-12-08.
- **Price tier.** The tier is chosen by prompt tokens (input + cache writes + cache reads) (`cost.py:44-49`, `:27-29`).
  Haiku 5.5 has a second tier above 100K prompt tokens, and the whole request pays it
  (`config/model_prices/2026-12-08.yaml`).
- **Price table version.** One file per version, never edited after costs are recorded against it
  (`config/model_prices/2026-12-08.yaml:3`). The version is stamped on every row.
- **`worst_case_usd`** = `request_worst_case(model, counted_prompt_tokens, max_tokens)` (`cost.py:57-60`): every
  prompt token at the higher of the input and 5-minute-write rates, plus output at its cap.
- **Billing unknown.** An `APIConnectionError`, such as a timeout after sending, sets `billing_unknown`
  (`extract.py:142`). `SpendGate.record` then settles the row at its **worst case**, not zero, and appends
  "(billing unknown: charged at worst case)" to `detail` (`worker.py:222-223`). An `APIStatusError` is treated as
  not billed and settles at the cost computed from `usage`, which is 0 because there is none.
- **Never sent.** A call refused by the guard, or one whose token count failed, is inserted directly as `settled`
  with `cost_usd = 0` (`worker.py:233-234`), `result = not_sent` or `provider_error`.

### Reserved vs settled
- `SpendGate.authorize` (`worker.py:207-217`) locks the case and fences the claim. It checks
  `case_spent + worst_case <= cap` and inserts a `reserved` row with `cost_usd NULL`, all in one transaction.
- `SpendGate.record` (`worker.py:219-235`) settles that row with the actual cost.
- A crash between the two leaves the row `reserved`. View `case_spend` (`0002_extraction.sql:57-60`) counts it at
  `worst_case_usd` (`coalesce(cost_usd, worst_case_usd)`), so the guard never under-counts.
- Settlement is not fenced: a fenced-out worker still settles, because the money is spent either way (`worker.py:11-14`).

### The case cap
- `Budget.case_cap(pages, lines)` = $0.25 × max(1, pages/5, lines/10), capped at 10x (`cost.py:87-93`).
- The worker calls it as `case_cap(pages, 1)` (`worker.py:261`), because lines are unknown before extraction. See gap G2.
- `extract` subtracts the ranking reserve before spending (`extract.py:101-102`).

### Call kinds
Only `extraction` exists. The ranking pass is configured (`config/model_budget.yaml` `calls.ranking`) and reserved
(`extract.py:102`), but nothing calls it, and `model_calls.call` would refuse a `ranking` row.

### Runs and resumes
- `jobs` has `UNIQUE (case_id, kind)` (`migrations/0001_intake.sql:51`): one extraction job per case.
- `resume` (`worker.py:123-142`) requeues the same job, up to `MAX_RESUMES = 3` (`:56`), against the same case budget.
- The "new run for new evidence" in `model_budget.yaml` `runs:` is not built. So today **every model call for a case
  comes from one job**: at most (1 + 3 resumes) × 2 attempts = 8 sent calls, all on one `case_id`.

### Gaps found (recorded, not fixed here)
| # | Gap | Effect on the KPIs |
|---|---|---|
| G1 | No ranking call; the reserve is deducted but never spent or recorded | Cost per intake is extraction only. Correct today; ADR 0033 must not assume a second call kind |
| G2 | The case cap is computed from pages only (`worker.py:261`) | A 1-page, 40-line order gets a $0.25 cap, not $1.00. Conservative, but "reference size" by the PRD (≤5 pages, ≤10 lines) and the cap the guard applied differ for long one-page orders |
| G3 | Thinking tokens are in `AttemptRecord.thinking_tokens` (`extract.py:49`) but not stored; `usage` has only `output_tokens` | Cannot split thinking from visible output per production call |
| G4 | `worker.py:299` logs `outcome.cost_usd`, which sums `rec.cost_usd` and so counts a billing-unknown call at 0. The row charges its worst case | The log line and the record disagree on billing-unknown cases. Datadog must mirror the record, not this line |

## 2. Computing both KPIs from the database alone

### Cost per intake
An intake is a case (`cases.id`).

```sql
SELECT c.id, c.dataset_epoch, coalesce(s.spent_usd, 0) AS cost_usd, coalesce(s.calls_sent, 0) AS calls_sent
FROM cases c LEFT JOIN case_spend s ON s.case_id = c.id;
```

- This includes every attempt, retry and resume, and cache reads and writes (they are priced in `cost_usd`).
- A billing-unknown call counts at its worst case (settled that way). A reserved-but-unsettled row counts at its
  worst case (through `coalesce`). A not-sent row counts as 0.
- This is exactly the guard's own number, `worker.case_spent` (`worker.py:180-182`).
- **Reported alongside, not hidden:** for each case, `settled_usd` (sum of `cost_usd`), `unsettled_reserved_usd`
  (sum of `worst_case_usd` where `state = 'reserved'`), and `billing_unknown_usd` (settled rows whose `detail` ends
  in the billing-unknown marker).
  - Matching on the `detail` marker is brittle. ADR 0033 proposes a column (section 9).

### Cost per confirmed order
- **Denominator:** `submission_intents` with `status = 'confirmed'`.
  - A confirmed intent carries its proof: exactly one of `confirmed_attempt_id` (a verified CREATED outcome) or
    `confirmed_lookup_id` (a verified lookup from recovery or conflict resolution)
    (`migrations/0011_recovery.sql:108-121`, `harbor/conflict_resolution.py:509`).
  - `submission_intents_one_open_per_case` (`0009_approval.sql:133`) allows one open intent per case. So the
    count is at most one per case.
- **Not the denominator:**
  - Destination orders read from the sandbox ERP. That is the ERP's record, not the app's, and a reset wipes it.
  - Intents in `outcome_unknown` or `dispatching`. An order may exist for them, but it is not proven, so it counts
    once it is confirmed.
- **Epoch.** Both sides are scoped to one dataset epoch: `cases.dataset_epoch` and `submission_intents.dataset_epoch`.
  These are set once and never changed (`migrations/0019_dataset_reset.sql:242-311`). A reset opens a new epoch,
  and the old epoch's sandbox orders are gone. Mixing epochs would divide old spend by new orders.
- **Numerator:** all model spend of the epoch's cases, confirmed or not. This includes cases that were rejected,
  linked as repeats, held, or never approved. That waste is part of what a confirmed order costs.

```sql
SELECT e.epoch,
       sum(coalesce(s.spent_usd, 0))                                      AS spend_usd,
       count(i.id)                                                         AS confirmed_orders,
       sum(coalesce(s.spent_usd, 0)) / nullif(count(i.id), 0)             AS cost_per_confirmed_order_usd
FROM (SELECT DISTINCT dataset_epoch AS epoch FROM cases) e
JOIN cases c ON c.dataset_epoch = e.epoch
LEFT JOIN case_spend s ON s.case_id = c.id
LEFT JOIN submission_intents i ON i.case_id = c.id AND i.status = 'confirmed'
GROUP BY e.epoch;
```

The join is safe because there is at most one confirmed intent per case. A confirmed intent never leaves
`confirmed`: reopen applies only to rejected submissions (ADR 0022).

## 3. What Gate 0 measured, and what it did not

Source: `docs/spike/gate0-extraction-spike.md` and `gate0-extraction-results.md` (run 2). The denominator is 36
intakes per cell: 12 development cases × 3 repeats; SD-03 is rejected before the model. Cost per intake equals
cost per extraction there, because the spike ran one job per intake.

| Lever | Status | Result (cost per intake p50 / p95 / max) |
|---|---|---|
| Model: Haiku 5.5 vs Sonnet 5.5 | **Measured** | Haiku medium $0.0014 / $0.0026 / $0.0027; Sonnet low $0.0164 / $0.0382 / $0.0382. Haiku is about 15x cheaper at p95 |
| Effort (Haiku): low vs medium | **Measured** | Low $0.0012 / $0.0019 / $0.0023; medium as above. Low failed criteria 2 and 5. For Sonnet, effort made no difference (0-132 thinking tokens) |
| Output and thinking share | Derivable from records | Output is **92%** of Haiku medium's cost (103,063 output tokens over 36 calls); 89% for Sonnet low |
| Prompt caching | **Not measured**; counterfactual computable for free | See below |
| Text vs page images | **Not measured** | Every parser sends text only (`harbor/parsing/`); no image path exists. Image-only PDFs were not exercised |
| Retry cap (`max_attempts`) | **Not measured** as a lever | 1 retry in 144 calls (Sonnet medium), 0 for Haiku. Too rare to measure a cost effect |

**Prompt caching, recomputed from recorded usage (Haiku medium, 36 intakes, sum):**
- Actual, with the cache warm because calls ran back to back (34 of 36 hit): **$0.0560**.
- With no cache (prefix at the input rate): $0.0653.
- With every call writing the cache and never reading it (sparse arrivals, more than 5 minutes apart): $0.0681.
- So a warm cache saves about 14%, and a cache that never hits costs about 4% *more* than no caching.
- In production the arrival spacing decides which one we get. The spike could not show that.

**Budgets:**
- The spike's ledger total is $3.4265 of the $10.00 cap (`eval/results/spike/ledger.jsonl`).
- `config/model_budget.yaml` `evaluation_spend` allows $2.00 per invocation.

## 4. What Datadog already has

### Objects as code (tpm-automation-platform)
- **Layout.** One JSON file per object under `datadog/`, named by the Datadog id: dashboards, monitors, synthetics,
  SLOs and `log_indexes`. Every exported object is listed in `datadog/manifest.json` with a `why`.
- **Sync.** `kpi/datadog_sync.py` runs `pull | diff | push`. `PATHS` (`:95-112`) has no metric-metadata kind, so
  unit and percentile settings are not under drift control.
- **`push` only PUTs existing ids**; it cannot create (`docs/datadog-as-code.md:26-32`). New objects follow the
  recorded create-then-adopt pattern of `kpi/copilot_assets.py` (`plan | apply`, idempotent by name), then are added
  to the manifest, pulled, and checked with `diff` until clean.
- **Drift CI.** `.github/workflows/datadog-drift.yml` runs a daily cron and runs on any PR touching `datadog/**`.
  - It runs `datadog_sync diff`, then `catalog_sync diff`.
  - **It goes red; it does not page.** The doc calls a red run "information, not an incident" (`:6-8`). It never
    pushes.
  - So "push before the PR merges" means: `push`, then `pull`, then a clean `diff`, then the PR's drift check
    goes green (`docs/datadog-as-code.md:117-119`).
- **Keys.** `DD_API_KEY` and `DD_APP_KEY` from `~/.zshrc`; `DD_SITE` defaults to `datadoghq.com`.

### Order-intake objects
**None.** There is no `order-intake` or `harbor` object, monitor, dashboard or `ml_app` in the account files. The app
has no `ddtrace`, `LLMObs`, metric or Datadog log code. `pyproject.toml` has no Datadog dependency.

### LLM Observability elsewhere in the estate
The pattern is ddtrace agentless.
- `LLMObs.enable(ml_app=..., agentless_enabled=True, site=DD_SITE, service=...)`, gated on `DD_API_KEY` and on
  ddtrace being importable. `enable` is wrapped so that a failure declines instead of crashing.
- Every LLM integration except anthropic is switched off first.
- **The anthropic integration is auto-patched.** Example: `esp-migration-agent/telemetry/llmobs.py:72-96`.
- **Root tags need `version`.** The LLM Obs intake indexes a root span's tags onto `ml_obs.trace` only when the
  trace carries `version:`. ddtrace reads `DD_VERSION` at import, so the ESP helper sets `ddtrace.config.version`
  after import (`llmobs.py:44-64`).
  - Run-level results go in trace-level tags with non-colliding keys (`run_outcome`, ...). A root span's own tags
    are unreliable in span search.
- **Custom span tags do not reach `ml_obs.*` metrics** (`docs/delivery/program-copilot-datadog.md:38-50`). A split
  by outcome needs our own metric or an LLM Obs event query.
- **Distribution precedent.** `pr_agent.review.cost_usd` is posted with `httpx` to `/api/v1/distribution_points`, one
  point per review (`pr-request-agent/app/observability.py:216-256`). Percentiles were enabled once through the tag
  configuration API and are recorded only in prose.
- **Cost in Datadog.**
  - `ml_obs.span.llm.total.cost` is in **nanodollars**, with unit metadata `nanodollar`. Widgets divide by 1e9 and
    pin the unit with `custom_unit_label` "$", or the conversion runs twice (RC1-405, `bwm-uny-qqs.json:2`,
    `:341-349`). Monitors use the raw number and are unaffected.
  - The closest analogue is monitor 337187704: ESP cost per unit of work, `sum(cost) / count(traces) / 1e9 > 0.4`.
- **Tests** disable telemetry by deleting `DD_API_KEY` or swapping in a fake `LLMObs`. No estate repo uses DogStatsD
  or `datadog_api_client`.
- **Seat walls.** Dashboards, monitors, LLM Obs and custom metrics are all already in use on this Pro account. No
  product new to the account is needed. Incident Management, On-Call and Bits AI are walled; none is needed here.
  Code Security stays off (RC1-359).

### Privacy constraint that shapes the design
- ADR 0032 section 1 names "(RC1-754) Datadog spans, tags, metrics and logs" as operational surfaces.
- The estate's default, **auto-patched anthropic tracing, records the prompt and the completion**: the rendered
  document and the extracted values. That would put source content on an operational surface on the first call.
- `tests/integration/telemetry/surfaces.py:3-4` expects RC1-754 to add its surfaces without changing a scenario.
