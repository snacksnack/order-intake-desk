# RC1-775 telemetry privacy inventory

Inspected before drafting ADR 0032. Base: `1cef3b0` (current `origin/main`, after PR #51), 2026-12-11. No
implementation changes. Read: RC1-775 through Jira REST (`seed.jira_cli get`; PRD trace NF-06, AT-35), every log
call, exception handler and refusal in `harbor/` and `sandbox_erp/`, the extraction, parsing, ERP and worker code
listed below, the migrations' trigger messages, and the installed `anthropic`, `botocore` and `httpx` logging code.
The column list was taken from a throwaway database migrated to 0019 (dropped afterwards).

"Source content" here means text that came from the customer's document: buyer name, ship-to and bill-to text,
line descriptions, notes, item codes as written, the PO number, and any other text in the original. "Case data"
means source content plus what reviewers enter about it. Line numbers are at `1cef3b0`.

## Paths that carry source content to a diagnostic today

| # | Path | Surface | Reached today |
|---|---|---|---|
| L1 | Malformed model output: `extract._parse` stores `str(ValidationError)[:300]` (`harbor/extraction/extract.py:191`). Pydantic's message includes `input_value=...`, which is the model's copy of a document value. | `model_calls.detail` | **Yes**, on any schema violation that names a field value |
| L2 | Provider error: `f"{type(exc).__name__}: {str(exc)[:200]}"` (`extract.py:113`, `:140`). The text is whatever the provider returned; a 400 can quote the request. | `model_calls.detail` | Possible: not under our control |
| L3 | `anthropic._base_client` logs `Request options: ...` at DEBUG with `json_data`, which is the whole prompt including the rendered document (`.venv/.../anthropic/_base_client.py:679-690`). | Logs at DEBUG (or `ANTHROPIC_LOG=debug`) | **Yes**, whenever DEBUG is on for root or `anthropic` |
| L4 | `botocore.endpoint` logs `Making request for ... with params` at DEBUG with the request dict (`.venv/.../botocore/endpoint.py:115`); `botocore.parsers` logs non-streaming response bodies (`parsers.py:256`). `logging_policy` filters only `botocore.auth`. | Logs at DEBUG | **Did not reproduce** (measured in Phase 2): with flexible checksums the PutObject body is a wrapper object and logs as its repr, not the bytes. Withheld anyway as a backstop: a botocore change could start logging bodies |
| L5 | Unhandled exceptions are rendered with their message: uvicorn logs `Exception in ASGI application` with the traceback (logger `uvicorn.error`); the worker loop has no handler, so `sys.excepthook` prints the traceback to stderr (`harbor/worker.py:373-378`). A psycopg error's text includes `DETAIL: Key (...)=(...)` or `Failing row contains (...)`, which repeats row values such as `po_normalized` or a draft. | Error logs, stderr | **Yes**, on any constraint violation or bug that escapes a handler |
| L6 | FastAPI's default 422 body for request validation: `{"detail": [{"loc", "msg", "type", "input"}]}`. `input` is the offending value, or the **whole body** when a required field is missing (for example a paste sent as `{"txt": "..."}`). No `RequestValidationError` handler is installed (`harbor/api/app.py:193-260`). | Error response body | **Yes**, behind auth (dependencies resolve before the body) |
| L7 | Correction and selection refusals quote the value: `quantity {value!r}`, `requested_date {value!r}`, `{field} {value!r} is not an amount` (`harbor/corrections.py:110`, `:117`, `:122`), `unit_price {value!r}` (`:161`), `no packaging unit {item['value']!r}` (`harbor/revisions.py:247`), `{choice['customer_id']!r}`, `{sku!r}` (`harbor/resolution.py:405`, `:466`, `:478`). They reach the 422 body through `revisions._refused` and `DecisionRefused` (`harbor/link_decisions.py:307-308`). | Error response body | **Yes**, for reviewer-entered values (often copied from the source) |
| L8 | Approval refusal `422 ORDER_INCOMPLETE` / `INPUTS_INCONSISTENT` carries `NotBuildable.problems` (`harbor/approval.py:266-268`), which quote values: `quantity {order_qty!r}`, `ship-to {id!r}`, `subtotal {...!r}` (`harbor/submission.py:126-161`). | Error response body | **Yes** |
| L9 | `409 STALE_REVISION` carries the current revision, the revisions since, and a field-level diff with old and new values and the reviewers' reasons (`harbor/revisions.py:205-226`). The screen uses it to re-apply a batch (`web/src/case/Tray.tsx:148`). | Error response body | **Yes**, by design (ADR 0018) |
| L10 | `log.error("case %s no longer parses: %s", c.case_id, exc)` (`harbor/worker.py:257`). The parsers the worker calls (`parse_pdf`, `parse_text`) put no document text in `RejectedInput`, but `parse_xlsx` puts the sheet title in it (`harbor/parsing/xlsx.py:28`) and `parse_artifact` the filename (`harbor/parsing/__init__.py:25`). | Logs | Not today; latent once xlsx reaches the worker |

Everything else below carries ids, codes, counts, statuses, hashes or fixed text.

## Python logging

Configuration: the worker calls `logging.basicConfig(level=INFO)` (`harbor/worker.py:356`). The API has none of its
own and runs under uvicorn's default config (`Dockerfile` CMD). `harbor.logging_policy` drops `botocore.auth` below
WARNING (signing material, RC1-762). Nothing else filters or formats records.

| Where | Level | Carries | Content |
|---|---|---|---|
| `harbor/worker.py:257` | ERROR | case id, `RejectedInput` text | L10 |
| `harbor/worker.py:299` | INFO | case id, status, hold code, cost | No |
| `harbor/worker.py:323`, `:329`, `:337` | WARNING | job id | No |
| `harbor/validation_jobs.py:123`, `:136` | INFO / WARNING | case, revision, report ids, flag, count | No |
| `harbor/erp_facts.py:81` | WARNING | fixed reason: read name, exception class or HTTP status | No |
| `harbor/erp_facts.py:138` | WARNING | clock skew, read name | No |
| `harbor/submit_worker.py:358`, `:367`, `:426`, `:440` | ERROR (`ALERT`) | case, intent, conflict ids, status, codes | No (see Alerts) |
| `harbor/submit_worker.py:457`, `:503`, `:539`, `:577`, `:675`, `:728`, `:747` | WARNING | job, lookup, attempt, event ids, reason code, `outcome.detail` | No: `detail` is value-free by contract (`harbor/erp.py:42`, `:61`, `error_code`, `rejection_code`) |
| `harbor/submit_worker.py:755` | INFO | `json.dumps(result.detail)` | No: every `Result` detail is ids, codes and counts (`:397-504`, `:520-568`) |
| `harbor/conflict_verify.py:78`, `:144` | WARNING | job, episode, lookup ids, state, reason code | No |
| `harbor/conflict_resolution.py:401`, `:434`, `:523` | WARNING | intent, episode, resolution ids, edge, actor | No |
| `harbor/datasets.py:405`, `:445`, `:525`, `:563` | WARNING | epoch, dataset, sandbox id, event id, actor | No |
| `harbor/api/oidc.py:90`, `:94`, `:102`, `:109` | WARNING | exception class, IdP error code and description, subject, groups claim | No source content. Identity data (subject, groups) is out of scope here |
| `harbor/db/__main__.py:9`, `sandbox_erp/seed.py:142` | print | migration names, dataset id | No |
| `sandbox_erp/` | none | no log calls | n/a |
| `anthropic._base_client` | DEBUG | request options with the prompt | L3 |
| `botocore.endpoint`, `botocore.parsers` | DEBUG | request params with the body; response bodies | L4 |
| `httpx` | INFO | `HTTP Request: METHOD URL "STATUS"` | No: Harbor and sandbox URLs carry ids, the dataset, and the hashed external reference (`harbor/submission.py:59-62`) |
| `httpcore` | DEBUG | connection and request events, no bodies | No |

`exc_info` and tracebacks: no Harbor call passes `exc_info` or calls `log.exception`. Tracebacks come only from
uncaught exceptions (L5). Trigger messages in migrations name ids and statuses only (`RAISE EXCEPTION` in 0001,
0009-0013 and later); the content risk is Postgres's own `DETAIL` on constraint violations, not our messages.

## Uvicorn and request logs

- `uvicorn.access` (default format): client address, request line (method, path, query), status. Paths carry case,
  link, intent and event ids, artifact SHA-256 and the reference version. Query parameters are `revision`, `limit` and
  the timeline `cursor`. No route takes content in its path or query. Bodies are never logged. **No content today.**
- `uvicorn.error`: start-up lines and unhandled exceptions with traceback (L5).
- Every response has `X-Request-Id`, a random UUID (`app.py:157-162`).

## Exception handlers and error response bodies

| Handler (`harbor/api/app.py`) | Body | Content today |
|---|---|---|
| `IntakeRejected` (`:193`) | code and message | No: messages are fixed text, sizes and page counts (`harbor/intake/service.py:69-112`). The filename is used for sniffing only (`_sniff_unsupported`), never echoed |
| `RevisionRefused` (`:197`) | code, message, `detail`, `current_revision` | L7, L9 |
| `ApprovalRefused` (`:204`) | code, message, `detail` | L8. Other details are ids and statuses |
| `RejectionRefused`, `DecisionRefused`, `DispatchControlRefused`, `DatasetRefused`, `ConflictResolutionRefused`, `SubmissionResumeRefused` (`:209-237`) | code, message, `detail` | `DecisionRefused` forwards L7 and L9 from corrections (`link_decisions.py:307-308`). The others carry ids, statuses, counts and codes |
| `OriginalRefused`, `EvidenceRefused`, `ScreenDataRefused`, `TimelineRefused` (`:239-255`) | code, message | No |
| `HTTPException` (`:257`) | `detail` dict or `str(detail)` | No: Harbor raises it with fixed messages; Starlette's 404/405 are fixed |
| `RequestValidationError` | **not overridden**: FastAPI default | L6 |
| Unhandled exception | Starlette's plain `Internal Server Error` | Body: no. Log: L5 |
| `same_origin_writes` 403 (`:174`) | `CROSS_SITE` and a fixed reason | No |
| Auth 401/403 (`harbor/api/auth.py`) | fixed messages | No |

## Job, hold and error columns

There is no `jobs.last_error`. The error and hold columns:

| Column | Writers | Content |
|---|---|---|
| `jobs.hold_reason` | `worker.py:118`, `:281` (`PARSE_FAILED:<code>`, outcome codes), `validation_jobs._finish`, `submit_worker._set_job` (codes and `CONFLICT:<detail>` / `INVALID:<detail>` with value-free `detail`), `conflict_resolution.py:430`, `:519`, migration 0011 recovery | No |
| `extraction_results.hold_reason` | `worker.py:272` | No: codes |
| `submission_resumes.hold_reason`, `dataset_fence_holds.*`, `dispatch_pause_holds.*` | resume, fence and pause writers | No: codes and statuses |
| `submission_attempt_outcomes.detail`, `submission_lookup_outcomes.detail`, `.classification`, `.retry_after_problem` | `submit_worker.py:175-225` | No: value-free by contract |
| `dataset_seed_answers.detail`, `.response` | `datasets.py` | No: sandbox control answers name datasets only |
| `case_events.reason` | `states.transition` callers | Mixed: system codes, plus reviewer-written reasons (rejection, link decisions, correction items, carry-forward). No system writer copies source text into it |
| `case_events.ref` | `states.transition` callers and triggers | No: ids, codes, statuses, `outcome.detail` (value-free), rejection reason codes |

## `model_calls`

Stored per call (`harbor/worker.py:192-233`): case, job, fencing token, call name, state, attempt, model, effort,
`max_tokens`, prompt/schema/parser/budget/price-table versions, `input_hash` (SHA-256 of the parsed document),
counted prompt tokens, worst case and actual cost, `usage` (token counts), latency, `stop_reason`, `result`
(`ok | malformed | refused | provider_error | not_sent`) and `detail`. **No request or response bodies.** The model's
output is stored in `extraction_results.raw_output` (evidence). `detail` is fixed text for `not_sent` and the
contract check (`contract_problems` names field paths only, `harbor/extraction/schema.py:99-122`), but carries L1
and L2.

## Alerts

The workers' alerts are ERROR log lines prefixed `ALERT` (`submit_worker.py:358`, `:367`, `:426`, `:440`): case,
intent and conflict ids, statuses and codes. **No content.** There is no other alert channel; Datadog monitors are
RC1-754.

## Columns: complete list of text and jsonb columns (migration 0019)

Classification proposed in ADR 0032 section 3. **A**: authorized, may hold source content (the canary allow-list).
**R**: reviewer or operator text: case data, served only with auth, but no system writer copies source text into it,
so it is not on the allow-list. **O**: operational: ids, codes, hashes, versions, statuses, identity; never content.

| Table | A | R | O |
|---|---|---|---|
| `parsed_documents` | `document` | | `input_hash`, `parser_version` |
| `extraction_results` | `draft`, `raw_output`, `exceptions` | | `hold_reason`, `status`, versions, `model`, `effort`, `input_hash` |
| `revisions` | `payload`, `basis` | `reason` | `kind`, `created_by`, `payload_sha256`, `rule_versions`, `source_set` |
| `validation_reports` | `report` | | `facts` (ERP prices and stock), `created_by`, versions, `report_sha256` |
| `validation_exceptions` | `message`, `detail`, `evidence` | | `code`, `rule`, `severity`, `outcome`, `field`, `sku`, `scope`, `exception_key` |
| `exception_events` | `detail` | `reason` | `code`, `rule`, `event`, `cause`, `field`, `sku`, `exception_key`, `actor` |
| `case_artifacts`, `deliveries` | `filename` | | `delivery`, `channel`, `kind`, keys, hashes, actors |
| `case_identities` | `po_original`, `po_normalized` (if the PO is content, Q2) | | `customer_id`, `role`, `scope`, `po_norm_version` |
| `submission_intents` | `command`, `po_normalized` (Q2) | | `no_create_proof` (codes), ids, hashes, `dataset`, `external_ref`, `status` |
| `submission_attempt_outcomes`, `submission_lookup_outcomes` | `response`, `response_raw`, `receipt_problems` | | `detail`, `classification`, `order_id`, `checked_*`, `retry_after_problem` |
| `submission_conflicts` | `evidence`, `po_normalized` (Q2) | | `codes`, `detected_by`, `intent_status`, `trigger_ref` |
| `conflict_verify_episodes`, `submission_conflict_resolutions` | `po_normalized` (Q2) | `reason`, `opened_reason` | the rest |
| `case_link_decisions` | `evidence` | `reason` | the rest |
| `case_links` | `detail` (comparison of two drafts) | | `kind`, `created_by` |
| `case_inherited_sources` | | | `segments` (segment ids), hash, version |
| `timeline_snapshot_entries` | `entry` (a page of the authorized timeline) | | |
| `conflict_requests` | `result` (stored replay of an authorized answer; confirm in Phase 2) | | the rest |
| `case_rejections` | | `reason` | `identity`, the rest |
| `case_events` | | `reason` | `ref`, statuses, `actor` |
| `approvals`, `approval_requests`, `approval_invalidations` | | | all (hashes, codes, `reasons` codes) |
| `dispatch_control_events`, `dataset_requests`, `submission_resumes` | | `reason` | the rest |
| `model_calls` | | | all, `detail` included (L1, L2 fixed by ADR 0032) |
| `jobs` | | | all |
| `sessions` | | | all (identity, not source content) |
| everything else (`artifacts`, `artifact_access`, `artifact_identities`, `cases`, `case_transitions`, `case_reopenings`, `intake_requests`, `revalidation_requests`, `dataset_*`, `dispatch_pause_holds`, `dataset_fence_holds`, `submission_attempts`, `submission_lookups`, `submission_resolution_evidence`, `timeline_snapshots`, `schema_migrations`) | | | all |

Not columns, also authorized: the originals in the object store (keyed by SHA-256), and the presigned link answer.

## Sandbox (the destination)

The sandbox legitimately holds the order: `orders.payload`, `idempotency_records.response` and
`fault_events.ground_truth` carry the PO reference from the command. Its customer, address and product tables hold
reference data, not source content. It has no log calls; its uvicorn access log shows `/v1/orders` with the dataset and
the hashed external reference as query parameters. Its error bodies are its own (they may echo the payload) and Harbor
stores them only as attempt evidence.

## Other surfaces found by the sweep

- The model request itself sends the document to the model provider. That is the processing path, not telemetry.
- `harbor/api/web.py` serves the built screen; the screen does not log API answers (`web/src` has no `console.*`).
- `eval/` and `scripts/` run locally against fixtures and are not deployed.
- Datadog: none yet (RC1-754).
