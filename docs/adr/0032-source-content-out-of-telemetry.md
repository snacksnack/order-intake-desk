# 32. Keeping source content out of operational telemetry

Status: Proposed (RC1-775, 2026-12-11). Phase 1: no code until this is reviewed.

## Context

NF-06 / AT-35: operational diagnostics never carry source document content; authorized case data still does.
`docs/rc1-775-inventory.md` lists every surface at `1cef3b0`. Most of the system already follows the rule: the ERP
adapter keeps `detail` value-free and puts destination text only in evidence columns (ADR 0012, 0021), hold reasons
are codes, alerts and worker log lines carry ids and codes, `model_calls` stores no request or response bodies, and
`logging_policy` drops signing diagnostics (ADR 0025).

The inventory found ten paths where content does reach a diagnostic (L1-L10): `model_calls.detail` from pydantic
and provider errors, third-party DEBUG logging of the prompt and of the uploaded original, unhandled-exception
tracebacks that repeat Postgres's `DETAIL`, FastAPI's default 422 body, and refusal bodies that quote values. None
of them is caught by anything today, and nothing would catch a new one.

## Decision

### 1. The rule is structural: diagnostics carry identifiers, never values

An operational surface may carry: ids, codes from a closed set, counts, lengths, statuses, versions, timestamps,
SHA-256 hashes, field paths (`header.ship_to`, `lines[3].quantity`), item indexes, exception class names, SQLSTATE
and constraint names. It never carries a value that came from a document, a model's output, a reviewer's input or a
destination's response.

Each writer is changed to build its text from those parts only. Redaction (searching text for content and masking
it) is not used as the guarantee anywhere: content cannot be recognized reliably, and a filter that misses one
encoding leaks. The single exception is the existing `logging_policy` signing filter, which is unchanged.

Operational surfaces: Python logs of every logger, uvicorn access and error logs, stderr, error and exception
response bodies, job and hold columns, `model_calls`, alerts, and (RC1-754) Datadog spans, tags, metrics and logs.

### 2. Mechanisms

**2.1 Our own writers** (fixes L1, L2, L6-L8, L10):

- `model_calls.detail` for malformed output: `schema: <n> errors at <paths> (<pydantic error types>)` built from
  `ValidationError.errors(include_input=False, include_context=False)`, using `loc` and `type` only;
  `json: <JSONDecodeError msg>` (position only, no text); the contract message is unchanged (paths only).
- `model_calls.detail` for provider errors: `<exception class> status=<HTTP status> request_id=<provider request id>`.
  The provider's message text is dropped.
- `worker.py:257`: logs `exc.code`, not `str(exc)`.
- Correction, selection and approval refusals name the field, the item index and the rule, never the value:
  `quantity is not a positive number` with `item: 2`, not `quantity 'abc' is not a positive number`. The approval
  `422 ORDER_INCOMPLETE` / `INPUTS_INCONSISTENT` body carries `problem_codes` (value-free) instead of `problems`;
  the full problems stay in the approval preview (`unbuildable`), which is an authorized case response.
- A `RequestValidationError` handler returns `{"error": {"code": "INVALID_REQUEST", "message": <fixed>,
  "fields": [{"loc": [...], "type": "..."}]}}`: no `input`, no `msg`, no `ctx`.

**2.2 A record factory for everything logged** (fixes L3-L5): `harbor/diagnostics.py`, installed once with
`logging.setLogRecordFactory` when `harbor.db` is imported (every process that touches case data imports it; the
same pattern as `logging_policy` at `harbor.storage` import). It acts on every record at creation, before any
handler, formatter, propagation or a future Datadog log handler sees it:

- `exc_info`: replaced by a value-free rendering stored on the record as structured fields (`error.type`,
  `error.sqlstate`, `error.constraint`, `error.frames` as `file:line function`), with `exc_info` set to `None` and
  `exc_text` set to that rendering. The exception message and `__cause__` / `__context__` messages are never rendered.
  Psycopg's `DETAIL` and `Failing row contains` can therefore never reach a log.
- Records below WARNING from loggers that log payloads (`anthropic`, `botocore`, `boto3`, `s3transfer`, `urllib3`,
  `httpcore`) keep their logger name and level but have their message replaced by `third-party diagnostic withheld`.
  This is by logger, not by content. `httpx` INFO (method, URL, status) is kept: Harbor's URLs carry no content.
- The worker installs `sys.excepthook` and `threading.excepthook` that log the uncaught exception through the factory
  and then exit as today. Uvicorn's `Exception in ASGI application` already goes through logging.

The factory does not inspect message arguments of Harbor's own calls: those are fixed by 2.1 and held by the test.

**2.3 Unchanged on purpose**: the ERP adapter's `detail`/`raw` split, hold-reason codes, `ALERT` lines,
`case_events.ref`, the sandbox, and the model request itself (the processing path, not telemetry).

### 3. Where the line falls for authorized surfaces

Authorized surfaces may hold source content. Each requires auth; the test checks it refuses without auth.

| Surface | Auth | Holds |
|---|---|---|
| `GET /api/cases/{id}` | `CASE_READ` | draft, extraction exceptions, validation exceptions, exception history |
| `GET /api/cases/{id}/evidence`, `/sources`, `/timeline`, `/approval` | `CASE_READ` | quotes, parsed segments, timeline entries, the business payload |
| `POST /api/cases/{id}/originals/{sha}/link` | `CASE_READ` | a presigned URL to the original |
| `POST /api/intakes`, `/paste` (201/200) | `INTAKE_CREATE` | the new case |
| `POST .../revisions`, `.../carry-forward`, `.../links/{id}/decision` (success) | `CASE_CORRECT` / `CASE_DECIDE` | the new revision |
| `GET /api/submissions/{id}/conflicts` | `CASE_READ` | conflict evidence |
| Stored evidence (the **A** column in the inventory), the originals in the object store | database / store credentials | as listed |

The four questions:

- **ERP request and answer bodies stored as attempt and lookup evidence** are authorized: `submission_intents.command`
  and `submission_*_outcomes.response`, `.response_raw`, `.receipt_problems`. The same rows' `detail`,
  `classification` and codes are operational and stay value-free (already true).
- **`case_events.ref`** is operational in kind even though the timeline shows it: ids, codes and statuses only. It is
  not allow-listed, so the sweep fails if a writer ever puts content in it. `case_events.reason` holds system codes
  and reviewer-written reasons (class **R**): case data, served only with auth, not allow-listed because no system
  writer copies source text into it.
- **Filenames** are content: customers name files after customers and POs. `case_artifacts.filename` and
  `deliveries.filename` are allow-listed; the canary is planted in the filename; no diagnostic carries a filename.
- **The sandbox's own logs and tables** are the destination's: it legitimately holds the order. They are outside the
  Harbor sweep. In tests the sandbox runs in-process, so its records are attributed by logger name (`sandbox_erp.*`)
  and excluded from the operational-log assertion explicitly, by name. It has no log calls today.

### 4. Catching a future writer

Two tests, both in the AT-35 suite:

1. **Classification is complete** (no canary, fast). Every `text`, `varchar`, `char`, `jsonb`, `json` and array
   column in the migrated schema must appear in `tests/integration/telemetry/columns.py` as exactly one of
   `AUTHORIZED` (with a one-line reason and the ADR section) or `OPERATIONAL`, and every listed column must exist. A
   new column fails the build until someone classifies it on purpose. Moving a column to `AUTHORIZED` is a reviewed
   diff in one file.
2. **The whole-database sweep**. After the scenarios, every such column of every table is scanned with
   `col::text ILIKE '%<canary>%'`. Any hit outside `AUTHORIZED` fails, naming `table.column` and the row id. The
   canary is an uppercase ASCII token (`ZQX` plus 21 hex digits, unique per test run) planted at the start of each
   field, so PO normalization, JSON escaping and 200-300 character truncations keep it whole and case folding is
   caught.

The log assertion captures every record at DEBUG: a handler on the root logger, with every existing logger set to
DEBUG and `propagate` forced on for the test, restored afterwards. It checks the formatted message, `exc_text`, and
every extra attribute on the record.

### 5. Behavior that changes (needs approval)

| Change | Today | After |
|---|---|---|
| `model_calls.detail` for malformed output and provider errors | pydantic and provider text, truncated | paths, error types, status, request id. Existing rows are left as they are (no rewrite); the sweep runs on fresh databases |
| 422 request-validation body | FastAPI `{"detail": [...]}` with `input` | `{"error": {"code": "INVALID_REQUEST", "fields": [{loc, type}]}}`, the shape every other refusal uses |
| Correction and selection refusal messages | quote the value | name field, item and rule. The screen shows `message` next to the item the reviewer entered, so nothing is lost there |
| Approval `ORDER_INCOMPLETE` / `INPUTS_INCONSISTENT` body | `problems` with values | `problem_codes`; the preview keeps the full problems |
| Exception logs and tracebacks | full message and chain | class, SQLSTATE, constraint, frames |
| `ANTHROPIC_LOG=debug`, botocore DEBUG | full request bodies | withheld. Debugging a provider payload means reading `extraction_results.raw_output` or a local run with the factory off, which is a code change, not a flag |
| `STALE_REVISION` 409 | carries the diff with values | **unchanged if Q1 is accepted** |

### 6. Tests (Phase 2)

`tests/integration/telemetry/`:

- `surfaces.py`: each surface is an object with a name, a kind (`operational` or `authorized`) and `collect()`
  returning `(where, text)` pairs: `CapturedLogs`, `RequestLog` and `ErrorLog` (a real uvicorn server on port 0 with
  the production log config, so access and error logs are real), `ErrorBodies` (every non-2xx body the scenarios
  received), `JobColumns`, `ModelCalls`, `Alerts` (records starting `ALERT`), `Stderr`, `DatabaseSweep`, and the
  authorized `CaseResponses` and `StoredEvidence`. RC1-754 adds `DatadogSpans`, `DatadogTags`, `DatadogMetrics` and
  `DatadogLogs` to the list without changing the scenarios or the assertions.
- `test_canary.py`: one scenario per path, each a fresh case: intake (upload with the canary in the filename, and a
  paste), extraction through the real `anthropic` client on a mock transport (no spend, and the SDK's own logging is
  exercised), validation against the in-process sandbox, a correction quoting the canary, approval, submission; and
  the failure paths: parse failure (a canary in an unreadable upload, and the worker's `PARSE_FAILED`), model
  refusal, malformed model output whose invalid field holds the canary, provider error whose message holds the
  canary, ERP error bodies echoing the payload at 409, 422, 4xx and 5xx, a timeout, a request-validation 422 whose
  body holds the canary, a correction refusal, an approval refusal, and a forced unique violation that escapes a
  handler. The canary goes in buyer name, ship-to and bill-to text, line descriptions, a notes line, the filename,
  and the PO number if Q2 is accepted.
- Assertions: absent from every operational surface, each named in the failure; present in each authorized surface
  that the scenario reached, and only there; every authorized route answers 401 without a session and the 401 body has
  no canary.
- xdist-safe: a unique canary per test, per-worker databases as today, the uvicorn server on port 0, log levels and
  the record factory restored in teardown. No serial marker needed.

## Consequences

- A diagnostic tells an operator what failed and where (case, job, field path, code), not what the document said.
  Investigating content means opening the case with auth, which is the point.
- A new column or log line that carries content fails CI. The cost is classifying each new column once.
- Third-party DEBUG output is less useful for local debugging.
- This does not make the audit log complete (RC1-778, RC1-779 remain open).

## Questions for review

- **Q1. `STALE_REVISION` diff.** It returns field values from the current revision to the reviewer who tried to save
  on a stale one; the screen uses it to re-apply the batch. Recommended: classify this one refusal as an authorized
  case response (it is auth-gated and scoped to the case), list it by name in the test, and leave it unchanged,
  because moving the diff to a GET is screen work (RC1-756). Alternative: move it now and change the screen.
- **Q2. The PO number.** It is source content and an identity key, stored in `case_identities`, `submission_intents`,
  `submission_conflicts`, `conflict_verify_episodes` and `submission_conflict_resolutions`. No diagnostic carries it
  today, and the external reference sent to the ERP is a hash. Recommended: plant the canary in the PO too and
  allow-list those `po_*` columns as authorized identity data.
- **Q3.** Approve the behavior changes in section 5.
