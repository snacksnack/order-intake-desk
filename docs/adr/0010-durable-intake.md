# 10. Durable intake: object first, then one transaction

Status: Proposed (RC1-741, 2026-12-08).

## Context
An intake may return success only once the original, the case and its processing job are durable. Retrying an
upload must return the same case, and a restart must not lose one. Originals live in S3 (ADR 0003) and cases in
Postgres; there is no transaction spanning both.

## Decision
1. **Validate first.** Only text-based PDFs and non-empty pasted text are accepted (RC1-755 adds .xlsx and .eml).
   Scanned PDFs, other formats, empty and oversized inputs are refused with an actionable message before
   anything is stored.
2. **Write the object first.** The original goes to S3 under `originals/sha256/<aa>/<sha256>`, using our own
   SHA-256, never the ETag. The write is create-only (`If-None-Match: *`) and carries a SHA-256 checksum the store
   verifies, so an original is never overwritten and a corrupted upload is refused. Postgres stores the key,
   never a URL.
3. **Then one transaction** inserts the artifact row, the case, the case-artifact link with delivery metadata,
   the queued extract job and the idempotency record. A crash before commit leaves at most an unreferenced
   object, never a case that points at a missing one.
4. **Idempotency.** The client sends an `Idempotency-Key`, scoped to the submitter. The same key with the same
   content returns the existing case (200); with different content it is refused (409). Concurrent retries
   collapse to one case through the primary key on (submitter, key).
5. **Append-only originals.** Database triggers refuse updates and deletes on artifacts, case links and
   idempotency records. The same document in two intakes shares one stored original.

The case, its job and its idempotency record are created atomically: one transaction, with failure injection at
`after_object_put` and `before_commit` showing nothing is committed and the retry completes
(`tests/integration/test_intake.py`).

## Consequences
- Unreferenced objects can accumulate after crashes. They are harmless (content-addressed) and a sweep can
  delete objects no artifact row references; retention lands with RC1-750.
- Local development and CI use VersityGW as the S3 stand-in, because MinIO no longer publishes images. It honors
  the features relied on here (checksums, create-only writes), checked against it in the integration tests.
- Authentication is a fail-closed placeholder until Okta lands with approval (RC1-747): in `dev-local` mode only
  loopback requests act as a fixed local user, and any other setting refuses every API call.
