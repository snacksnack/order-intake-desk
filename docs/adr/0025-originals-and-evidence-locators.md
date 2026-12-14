# 25. Originals through presigned URLs, and evidence locators

Status: Accepted (RC1-762, 2026-12-10, after implementation review of PR #33).

## Context
PRD 6.2 (clicking a field or exception opens the page, cell or quoted text), 13.1 (`GET /api/cases/{id}/evidence`:
authorized metadata and source previews, raw access through short-lived scoped URLs) and IN-06 (an unverifiable
reference must not be presented as source-confirmed). ADR 0003 promised presigned URLs and CORS rules in the repo.

What existed:
- Originals are stored once per SHA-256 (`originals/sha256/xx/<sha>`), create-only and checksum-verified (ADR 0010).
  `artifacts` is global (no scope column); `case_artifacts` links a case to an artifact; only `cases` carries scope.
- Every segment has a stable id and a locator: PDF page/line/box, spreadsheet sheet/cell, or text/.eml character
  offsets. `parsed_documents` is keyed by (case, position, parser_version); the worker parses position 1.
- Evidence references, by origin:
  - the extracted draft: `{segment, quote}`, no artifact (the segment prefix `a1` is position 1); the parser version
    is on `extraction_results`;
  - selections, corrections and acceptances (ADR 0018): `{artifact, segment, quote}`, verified against the case's
    latest parse at the time, with the parser version not recorded. Choices carry the revision that made them and
    are copied unchanged into later revisions;
  - resolution reasons and validation reports: copies of the two above;
  - link decisions (ADR 0024): like corrections, also with no parser version;
  - `case_inherited_sources`: the exact parser version and segments an applied amendment granted.
- The case view returned each artifact's `object_key`. Reads are not audited; `case_events` records status changes.

The design was agreed on RC1-762 on 2026-12-10. Reid's decisions: the client names an original by SHA-256;
`object_key` leaves the case view; `case.read` plus scope; own and applied-amendment membership; attachment
disposition; no URLs in `/evidence` or in the audit; CORS changed only by an operator. His adjustments: record parse
provenance for new evidence (a timestamp proves nothing: revisions use transaction-start `now()`, and a grant may
deliberately use an older parse), with a documented legacy fallback that reports ambiguity; resolve history by each
reference's originating extraction, choice or decision; state 120 s as the signed lifetime and test accepted skew;
make rate limiting and the audit insert atomic; verify the browser's ranged GET, and don't claim HEAD.

## Decision

### 1. Who may open which original
`POST /api/cases/{id}/originals/{sha256}/link` needs `case.read`; the case must be in the caller's scope. The case
must hold the original (`case_artifacts`) or have been granted it by an applied amendment (`case_inherited_sources`,
which only a committed `apply_amendment` writes). Anything else, including another scope's case, an unknown case and
an original the case does not hold, answers 404 alike; a malformed SHA-256 answers 422.

Within a scope a reader may open any case, so membership is not an access boundary there. It binds the audit row
and the evidence to an original the case really holds, so a link can never present one case's bytes as another's.

- A closed secondary (`linked_closed`, `linked_repeat`, `rejected`) still serves its own originals, as history.
- Through the logical case, a secondary exposes only what an applied amendment granted. A dismissal,
  `reject_same_po`, `refer_external` or `close_repeat` grants nothing. A repeat delivery with different bytes is
  opened through the repeat case.

POST, not GET: minting writes the audit row, and the existing same-origin check covers it.

### 2. The object key never comes from the client
One query finds the case (in scope), then its own original with that SHA-256, else a grant, joined to
`artifacts.object_key`. The client's string is compared, never used to build a key. A minted URL cannot be bent:
changing the key, the content type, the disposition, or dropping the overrides breaks the signature (403).

### 3. Shared bytes
Identical bytes are one object, even across scopes. That is not a leak path: a URL is signed only after the
membership check, yields only bytes the caller may already read, and names no other holder. Repeat detection is
scoped (ADR 0017), so another scope's copy changes nothing visible at intake. Keys are derived from content, so they
are guessable for content someone already has: privacy rests on the bucket being private and on authorization before
signing, never on key secrecy. A URL is a bearer token for its lifetime, so it is never written to logs or to the
audit. Deleting originals under IN-08 retention must count references across cases (a later story).

**Signing diagnostics are suppressed.** botocore's signer (logger `botocore.auth`) logs at DEBUG the canonical request
(X-Amz-Credential and, for temporary credentials, X-Amz-Security-Token), the string to sign and the exact signature:
enough to rebuild a presigned URL (found in review of PR #33 and reproduced; no other botocore logger carries them
while presigning). `harbor.logging_policy` installs one filter on that logger when `harbor.storage` is imported,
before any client exists, and never toggles it per call, so it holds for every thread. A logger's filters run before
its handlers and before propagation, so it also holds with root or `boto3.set_stream_logger("botocore")` at DEBUG.
Records below WARNING from `botocore.auth` are dropped; higher ones have signing values redacted. Limit: a
`logging.config.dictConfig` entry for `botocore.auth` itself would replace its filters; Harbor has none.

### 4. Presigning
- Signed locally by botocore (SigV4): no call to the store. No HEAD first: the database is the source of truth and
  ADR 0010 writes the object before the row. Nothing in the app detects an individually missing original (`/readyz`
  checks only that the bucket is reachable); if one were missing, the browser would get the store's 404.
- `ResponseContentType` = the stored media type (verified at intake); `ResponseContentDisposition` = `attachment`
  with a server-made name (`case-<id8>-<position>.<ext>`). The uploaded filename is untrusted and never goes into a
  header.
- **120 s is the signed lifetime**: `expires_at` = the signature's X-Amz-Date + 120 s, recorded with the audit row.
  The store judges both times against its own clock. If our clock runs slow, the URL dies early (fails closed). If it
  runs fast, the store accepts the URL until its own clock reaches `expires_at`: measured on VersityGW, a signature
  dated 600 s ahead was accepted, so a URL could stay usable up to 720 s after issue; 3600 s ahead was refused
  ("not yet valid"). Assumption: the app hosts and the store keep synchronized clocks (NTP on Fly and in AWS). The
  120 s bounds availability only while that holds.
- AWS S3, verified against the real bucket at the RC1-757 deploy (2026-12-14, `scripts/check_s3_links.py`, 14/14):
  a fresh link serves the bytes with the forced type and attachment; unsigned, expired, HEAD and tampered (key, type,
  disposition) requests get 403; a ranged GET from the public origin gets 206 with the CORS grant, and another origin
  gets none. A signature dated 600 s ahead was accepted and 3600 s ahead refused ("Request is not yet valid"), the
  same as VersityGW, so the 720 s worst case above holds on AWS too.

### 5. Untrusted text is data
Document text leaves only as JSON strings. Every response carries `X-Content-Type-Options: nosniff`, and every
`/api/*` response `Cache-Control: no-store` (they hold document text, and a link answer holds a bearer URL). The raw
original cannot carry nosniff: S3's response overrides do not include it, and neither VersityGW nor S3 sends it. Its
defenses are the forced content type, the attachment disposition, and the bucket being another origin (it never sees
our cookies). The reviewer screen (RC1-760) fetches bytes over CORS into a viewer; it does not embed the URL.

### 6. Audit and rate limit: one transaction
Migration 0015 adds append-only `artifact_access`: case, scope, actor, SHA-256, own or inherited, source case and
position, the grant id, `signed_at`, `expires_at` (a CHECK pins the 120 s), request id. No URL, no signature. A
binding trigger refuses a row whose original the case may not see.

`mint_link`, in one transaction: find the original -> `pg_advisory_xact_lock(7620001, hashtext(actor))` -> count the
actor's rows in the last 60 s -> refuse at 60 (429, `Retry-After`) -> sign -> insert -> commit -> return the URL. The
lock serializes count-and-insert per actor across app instances. If signing, the insert or the commit fails, no URL
is returned. Refused lookups (404) are not counted. Reading `/evidence` is not audited, like `GET /cases/{id}`.

### 7. Evidence references and their provenance
**New evidence records the parse it was verified against.** `harbor.corrections.with_sources` adds
`source: {case_id, position, parser_version}` to every verified quote, in `revisions.corrected` (corrections,
selections, acceptances, and an applied amendment's items) and on a link decision's own evidence. `parse_batch` still
accepts exactly `artifact, segment, quote` from the client, so a client cannot supply a source. Identity terms never
compare evidence (it is `wording`), so no identity hash changes. Nothing already stored is rewritten.

**`GET /api/cases/{id}/evidence[?revision=N]`** (default: current) answers `artifacts` (metadata, no keys),
`segments` (text and locator, keyed by case/position/parser_version/segment), `references` and a `summary`. Sections:
- `revision`: every reference in revision N's payload. A choice's references carry `origin_revision`, the revision
  that made the choice.
- `validation`: the latest report of revision N.
- `decisions`: decisions that compared revision N, on either side. A decision on another revision is not listed.
- `inherited`: grants applied at revisions <= N.

Each reference resolves against its originating parse:
- implicit (draft, and the report's copies of it): the parse of revision N's extraction
  (`revisions.extraction_result_id` -> `extraction_results.parser_version`), at the position its prefix names;
- `source` recorded: exactly that parse;
- inherited: the grant's recorded parser version;
- **legacy fallback** (explicit, no `source`): candidates are every parse of every original it could have cited: the
  case's own originals with that SHA-256 (all parser versions) plus, for a choice, grants applied up to its originating
  revision; for a decision, both cases' own originals. Exactly one candidate: `provenance: legacy_inferred`. None:
  `ARTIFACT_NOT_IN_CASE`; several: `PROVENANCE_AMBIGUOUS`. No timestamps are used.

The quote is checked again with `check_value`, the rule extraction and corrections use. A failure (`UNKNOWN_SEGMENT`,
`QUOTE_NOT_IN_SEGMENT`, `ARTIFACT_MISMATCH`, `PARSE_MISSING`) is reported per reference as `unresolved`; the answer is
still 200, and the screen must not show that value as source-confirmed (IN-06).

### 8. Bucket CORS
`config/bucket-cors.json`: one rule. AllowedOrigins: `HARBOR_PUBLIC_ORIGIN` only. AllowedMethods: **GET only**.
AllowedHeaders: `Range`. ExposeHeaders: Accept-Ranges, Content-Disposition, Content-Length, Content-Range,
Content-Type. MaxAgeSeconds 600. The ticket said GET/HEAD; HEAD is left out because links are signed for GET and a
GET-signed URL refuses HEAD (measured 403), so allowing it would promise a flow that does not exist.

`scripts/bucket_cors.py`: `check` compares the normalized live rules with the rendered file and exits 1 on any drift
(missing rules, extra rules, different values), printing both sides; it never writes. `apply` is run by an operator:
it prints before, writes, checks. `render` prints the rules. Origins are bare, `https` except localhost, never `*`.
Nothing applies automatically: not CI, not the app, not a deploy. CI checks against throwaway VersityGW buckets that
the tests set up through the S3 API.

## Measured, no model spend
- **Frozen dev runs:** revision 1 and its report for the 36 frozen Haiku 5.5 medium extractions hold 1,471 evidence
  references (1,030 in payloads, 441 in reports), all implicit, all at position 1. Every one resolves against its
  fixture's parse, whose `input_hash` equals the run's (the very parse the extraction read).
  `tests/test_evidence.py::test_measured_every_frozen_reference_resolves_to_a_locator`.
- **VersityGW v1.12.0** (tests/integration/test_originals.py): signed 119 s ago: 200; 121 s ago: 403 "Request has
  expired"; 600 s ahead: 200 (accepted skew); 3600 s ahead: 403 "not yet valid". Key, content-type or disposition
  changed, or overrides dropped: 403. The forced type and attachment disposition are served. Ranged GET from the
  public origin: 206 with the exact bytes, Content-Range exposed. Preflight from another origin, for PUT or for an
  unlisted header: 403. HEAD with a GET-signed URL: 403. An unsigned GET: 403 whatever the origin (CORS is not access
  control).
- **Rate limit at the boundary:** 57 rows in the window, 10 simultaneous requests (held 50 ms inside the lock): 3
  succeed, 7 get 429, 60 rows. A failure at signing, after signing, or before commit leaves no row and no URL.
- **Logs at DEBUG** (tests/test_logging_policy.py): 8 threads presign with a session token while root and botocore
  log at DEBUG; no record holds a signature, the token or a signed query, and nothing from `botocore.auth` is
  emitted. Control: with the filter removed, the same capture holds the signature and the token.
- **Operator path:** `check` on a bucket with no rules exits 1 with `"actual": null`; `apply` writes and the follow-up
  check exits 0 (run by hand on a local throwaway bucket, 2026-12-10; CI never runs `apply`).

## Consequences
- RC1-760 can show a field's page, cell or quote from `/evidence` alone and open the original with one link per click.
- Every link handed out has an audit row; volume per actor is bounded; a fast clock can stretch a URL's availability,
  which the clock-sync assumption covers.
- Legacy references written before RC1-762 resolve today (one parse version exists). After a parser upgrade, they
  become `PROVENANCE_AMBIGUOUS` rather than silently resolving against the wrong parse.
- Open: reference-counted deletion of shared originals for IN-08 retention;
  multi-attachment extraction (RC1-755) relies on the `a<n>` prefix mapping to position n.
