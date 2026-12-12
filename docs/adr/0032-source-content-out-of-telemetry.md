# 32. Keeping source content out of operational telemetry

Status: Accepted (RC1-775, revision 2; accepted by Reid 2026-12-11). Implemented in PR #53 (c5dd138).

Revision 2 records the review decisions and what the build settled:
- Q1-Q3 decided by Reid's delegation (2026-12-11): the recommended options, chosen as the most production-like that
  are also quick (see "Decided in review" at the end);
- the approval refusal carries `problem_count`, not new problem codes: the preview already lists the problems, so a
  second code set would add nothing (section 2.1);
- the factory is also installed at `harbor.storage` import, next to `logging_policy` (section 2.2);
- field paths show `<key>` for any part that is not a lower-case field name, and always for the key of an
  unexpected-key error (section 2.1);
- L4 (botocore logging the original) did not reproduce: the PutObject body is a checksum wrapper and logs as its
  repr. The withholding stays as a backstop (section 2.2);
- the tests as built (section 6).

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
  `ValidationError.errors(include_input=False, include_context=False)`, using `loc` and `type` only. A path part
  that is not a lower-case field name, and the key of an `extra_forbidden` error, is shown as `<key>`: such a key
  came from the model's output (`harbor.diagnostics.field_path`);
  `json: <JSONDecodeError msg>` (position only, no text); the contract message is unchanged (paths only).
- `model_calls.detail` for provider errors: `<exception class> status=<HTTP status> request_id=<provider request id>`.
  The provider's message text is dropped.
- `worker.py:257`: logs `exc.code`, not `str(exc)`.
- Correction, selection and approval refusals name the field, the item index and the rule, never the value:
  `quantity is not a positive number` with `item: 2`, not `quantity 'abc' is not a positive number`. The approval
  `422 ORDER_INCOMPLETE` / `INPUTS_INCONSISTENT` body carries `problem_count` instead of `problems`; the full
  problems stay in the approval preview (`unbuildable`), which is an authorized case response.
- A `RequestValidationError` handler returns `{"error": {"code": "INVALID_REQUEST", "message": <fixed>,
  "fields": [{"loc": [...], "type": "..."}]}}`: no `input`, no `msg`, no `ctx`.

**2.2 A record factory for everything logged** (fixes L3 and L5, backstops L4): `harbor/diagnostics.py`,
installed once with `logging.setLogRecordFactory` when `harbor.db` or `harbor.storage` is imported (every process
that touches case data or originals imports one of them; the same pattern as `logging_policy`). It acts on every record at creation, before any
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
   `AUTHORIZED` (with a one-line reason), `REVIEWER_TEXT` or `OPERATIONAL`, and every listed column must exist. A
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
| Approval `ORDER_INCOMPLETE` / `INPUTS_INCONSISTENT` body | `problems` with values | `problem_count`; the preview keeps the full problems |
| Exception logs and tracebacks | full message and chain | class, SQLSTATE, constraint, frames |
| `ANTHROPIC_LOG=debug`, botocore DEBUG | full request bodies | withheld. Debugging a provider payload means reading `extraction_results.raw_output` or a local run with the factory off, which is a code change, not a flag |
| `STALE_REVISION` 409 | carries the diff with values | unchanged (Q1): a named authorized response |

### 6. Tests (as built)

`tests/integration/telemetry/`:

- `columns.py`: every text-like column as `AUTHORIZED` (with its reason), `REVIEWER_TEXT` or `OPERATIONAL`.
  `test_columns.py` fails on an unclassified, a vanished or a doubly classified column.
- `surfaces.py`: each surface has a name, a kind (`operational` or `authorized`) and a way to find the canary.
  Operational: `application logs`, `request logs` (`uvicorn.access`), `server error logs` (`uvicorn.error`),
  `alerts` (records starting `ALERT`), `error response bodies`, `job and hold columns`, `model_calls rows`,
  `whole-database sweep`. Authorized: `case responses`, `stored evidence`, `409 STALE_REVISION diff`. Logs are
  captured from the root logger with every logger at DEBUG and propagating; the capture checks the message, the
  exception text, the exception as a formatter would render it, and every extra attribute. The sandbox's loggers are
  excluded by name. RC1-754 adds Datadog surfaces to `Probe.surfaces` without changing a scenario.
- `test_canary.py`: a canary per test (`ZQX` plus 21 hex digits) in the buyer name, ship-to, a line description, a
  notes line, the PO number and, for uploads, the filename. The API runs under a real uvicorn server on an ephemeral
  port with its default log configuration; extraction runs through the real model SDK on a mock transport (no
  spend). Scenarios: a submitted order; uploads (415, 422 unreadable, accepted); request-validation 422s (missing
  field, wrong types, an unexpected key); a forced unique violation escaping the intake handler (500); a stored
  original that no longer parses; model refusal, malformed output and provider error; refused corrections and a
  stale save; an unbuildable approval; destination answers 409, 422, 400 and 503 echoing the payload, and a timeout.
  Each asserts the canary is on no operational surface, that the authorized surfaces it reached hold it, that every
  database hit is an `AUTHORIZED` column, and that each authorized route answers 401 without an identity and the
  401 carries no canary.
- `tests/test_diagnostics.py`: the factory, the field paths, and the worker's uncaught-exception hooks (stderr).

Verified against the code without the fixes: with `harbor/` at `1cef3b0`, 14 of 15 canary tests fail; without the
factory, the SDK prompt and the escaped database error are caught; with the old `extract.py`, `model_calls.detail` is
caught.

## Consequences

- A diagnostic tells an operator what failed and where (case, job, field path, code), not what the document said.
  Investigating content means opening the case with auth, which is the point.
- A new column or log line that carries content fails CI. The cost is classifying each new column once.
- Third-party DEBUG output is less useful for local debugging.
- This does not make the audit log complete (RC1-778, RC1-779 remain open).

## Decided in review

Reid delegated the three questions (2026-12-11): the most production-like option that is also quick.

- **Q1. `STALE_REVISION` diff: kept** as one named authorized response. It is auth-gated and scoped to the case, and
  the screen re-applies a batch from it; moving the diff to a GET is screen work (RC1-756).
- **Q2. The PO number: content.** The canary is planted in it, and the `po_*` identity columns are `AUTHORIZED`.
  No diagnostic carries it; the external reference sent to the ERP is a hash.
- **Q3. The section 5 changes: applied**, with `problem_count` in place of problem codes.
