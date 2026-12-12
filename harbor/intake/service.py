"""Accept one intake and return only once the original, the case and its processing job are durable.

Order of operations (ADR 0010):
1. Validate the input. Anything that is not a text-based PDF or non-empty pasted text is refused with an
   actionable error before anything is stored.
2. If this submitter already used this idempotency key, return that case (same content) or refuse (409).
3. If these exact bytes already reached a case in this scope and dataset epoch (RC1-745, RC1-774), record a repeat
   delivery and answer with that case's logical case: no new case, no job, no model spend. After a dataset reset
   the same bytes start a new case in the new epoch; the old case stays as it was.
4. Write the original to S3 under its SHA-256 key. The write is create-only and idempotent.
5. In one Postgres transaction, holding the dataset lock (shared, taken first, before the epoch is chosen and before
   the duplicate lookup; ADR 0031 section 9): artifact row, case (stamped with the current epoch), case-artifact link,
   the first delivery, the epoch's artifact identity, the extract job and the idempotency record. A crash before commit
   leaves at most an unreferenced object, never a case that points at a missing one; a retry with the same key then
   completes it. If a concurrent upload of the same bytes claimed the artifact identity first, this one becomes its
   repeat (step 3).
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

import psycopg
from psycopg.types.json import Jsonb

from harbor.datasets import epoch_status, lock_shared
from harbor.db import connect
from harbor.exception_history import history as exception_history
from harbor.hashing import sha256_bytes, sha256_json
from harbor.identity import summary as identity_summary
from harbor.parsing import RejectedInput, parse_pdf, parse_text
from harbor.readiness import approval_readiness
from harbor.rejection import summary as rejection_summary
from harbor.storage import ObjectStore, object_key

PDF_MEDIA_TYPE = "application/pdf"
TEXT_MEDIA_TYPE = "text/plain; charset=utf-8"


class IntakeRejected(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message = status, code, message


@dataclass(frozen=True)
class Limits:
    max_file_bytes: int
    max_pdf_pages: int

    @classmethod
    def from_profile(cls, profile) -> "Limits":
        limits = profile.model_extra["intake_limits"]
        return cls(limits["max_file_bytes"], limits["max_pdf_pages"])


@dataclass(frozen=True)
class Accepted:
    case_id: str
    replayed: bool
    repeat_of: str | None = None   # the case that first received these bytes, when this was a repeat delivery


class _AlreadyClaimed(Exception):
    """A concurrent upload of the same bytes in this scope committed its case first."""


def _sniff_unsupported(data: bytes, filename: str) -> str:
    name = filename.lower()
    if data.startswith(b"PK") or name.endswith((".xlsx", ".xls", ".csv")):
        return "Spreadsheet orders are not accepted yet. Upload a PDF purchase order or paste the order text."
    if name.endswith(".eml") or data[:200].lower().startswith((b"from:", b"received:", b"return-path:")):
        return "Email files are not accepted yet. Open the email and paste its text instead."
    if data[:4] in (b"\x89PNG", b"\xff\xd8\xff\xe0", b"\xff\xd8\xff\xe1") or name.endswith((".png", ".jpg", ".jpeg")):
        return "Images are not accepted. Upload a text-based PDF or paste the order text."
    return "Upload a text-based PDF purchase order, or paste the order text."


def validate_upload(data: bytes, filename: str, limits: Limits) -> int:
    """Returns the page count of an acceptable PDF; raises IntakeRejected otherwise."""
    if not data:
        raise IntakeRejected(422, "EMPTY_INPUT", "The file is empty. Choose the purchase order PDF again.")
    if len(data) > limits.max_file_bytes:
        raise IntakeRejected(413, "FILE_TOO_LARGE",
                             f"The file is {len(data):,} bytes; the limit is {limits.max_file_bytes:,}.")
    if not data.startswith(b"%PDF-"):
        raise IntakeRejected(415, "UNSUPPORTED_FORMAT", _sniff_unsupported(data, filename))
    try:
        doc = parse_pdf(data)
    except RejectedInput as exc:
        messages = {
            "NO_TEXT_LAYER": "This PDF has no text layer (it looks scanned). Export a text PDF from the source "
                             "system or paste the order text.",
            "UNREADABLE_FILE": "This PDF could not be read. Re-export it or paste the order text.",
        }
        raise IntakeRejected(422, exc.code, messages.get(exc.code, exc.detail)) from exc
    pages = doc.metadata["pages"]
    if pages > limits.max_pdf_pages:
        raise IntakeRejected(422, "TOO_MANY_PAGES", f"The PDF has {pages} pages; the limit is {limits.max_pdf_pages}.")
    return pages


def validate_paste(text: str, limits: Limits) -> bytes:
    data = text.encode("utf-8")
    if not text.strip():
        raise IntakeRejected(422, "EMPTY_INPUT", "The pasted text is empty. Paste the order text and send again.")
    if len(data) > limits.max_file_bytes:
        raise IntakeRejected(413, "TEXT_TOO_LARGE",
                             f"The pasted text is {len(data):,} bytes; the limit is {limits.max_file_bytes:,}.")
    parse_text(data)
    return data


Hook = Callable[[str], None]


def accept(database_url: str, store: ObjectStore, *, actor: str, scope: str, idempotency_key: str, channel: str,
           data: bytes, media_type: str, pages: int | None, filename: str | None, declared_type: str | None,
           request_id: str, hook: Hook | None = None) -> Accepted:
    """Make one validated intake durable. `hook` is a test-only fault-injection point; production passes None."""
    sha = sha256_bytes(data)
    request_sha = sha256_json({"channel": channel, "artifact": sha})
    hook = hook or (lambda point: None)

    with psycopg.connect(database_url) as conn:
        prior = _prior(conn, actor, idempotency_key, request_sha)   # a replay returns its case, whatever the epoch
        if prior:
            return prior
        if _artifact_case(conn, scope, _epoch(conn), sha):   # unlocked: only saves the object write
            repeat = _repeat(conn, actor=actor, scope=scope, idempotency_key=idempotency_key,
                             request_sha=request_sha, sha=sha, channel=channel, filename=filename,
                             request_id=request_id)
            if repeat is not None:
                return repeat

    key = store.put_original(data, sha, media_type)
    hook("after_object_put")
    case_id = str(uuid.uuid4())
    delivery = {"channel": channel, "received_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "declared_media_type": declared_type, "size_bytes": len(data), "request_id": request_id}
    with psycopg.connect(database_url) as conn:
        for _ in range(3):   # a reset between a lost claim and its repeat lookup: try again in the new epoch
            try:
                with conn.transaction():
                    lock_shared(conn)
                    epoch = _epoch(conn)
                    hook("epoch_chosen")
                    # No conflict target: object_key is derived from sha256, and two concurrent inserts of the same
                    # artifact can meet on either unique index first (RC1-796). A different artifact cannot share a key.
                    conn.execute("INSERT INTO artifacts (sha256, object_key, size_bytes, media_type, pages) "
                                 "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                                 (sha, key, len(data), media_type, pages))
                    conn.execute("INSERT INTO cases (id, channel, submitted_by, scope, dataset_epoch) "
                                 "VALUES (%s, %s, %s, %s, %s)", (case_id, channel, actor, scope, epoch))
                    # Waits for a concurrent upload of the same bytes; if that one commits, this becomes its repeat.
                    claimed = conn.execute("INSERT INTO artifact_identities (scope, dataset_epoch, artifact_sha256, "
                                           "case_id) VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING case_id",
                                           (scope, epoch, sha, case_id)).fetchone()
                    if claimed is None:
                        raise _AlreadyClaimed
                    conn.execute("INSERT INTO case_artifacts (case_id, position, artifact_sha256, filename, delivery) "
                                 "VALUES (%s, 1, %s, %s, %s)", (case_id, sha, filename, Jsonb(delivery)))
                    conn.execute("INSERT INTO deliveries (case_id, artifact_sha256, kind, channel, submitted_by, "
                                 "idempotency_key, filename, request_id) VALUES (%s, %s, 'first', %s, %s, %s, %s, %s)",
                                 (case_id, sha, channel, actor, idempotency_key, filename, request_id))
                    conn.execute("INSERT INTO jobs (case_id, kind) VALUES (%s, 'extract')", (case_id,))
                    conn.execute("INSERT INTO intake_requests (submitted_by, idempotency_key, request_sha256, case_id) "
                                 "VALUES (%s, %s, %s, %s)", (actor, idempotency_key, request_sha, case_id))
                    hook("before_commit")
            except _AlreadyClaimed:
                repeat = _repeat(conn, actor=actor, scope=scope, idempotency_key=idempotency_key,
                                 request_sha=request_sha, sha=sha, channel=channel, filename=filename,
                                 request_id=request_id)
                if repeat is not None:
                    return repeat
                continue   # the claiming case's epoch was retired meanwhile: these bytes start a case in the new one
            except psycopg.errors.UniqueViolation:
                # A concurrent request with the same key committed first: answer as its replay.
                prior = _prior(conn, actor, idempotency_key, request_sha)
                if prior:
                    return prior
                raise
            break
        else:
            raise RuntimeError("intake lost the artifact identity to a reset three times")
    assert key == object_key(sha)
    return Accepted(case_id, replayed=False)


def _epoch(conn) -> int:
    return conn.execute("SELECT dataset_current_epoch() AS e").fetchone()[0]


def _artifact_case(conn, scope: str, epoch: int, sha: str) -> str | None:
    row = conn.execute("SELECT case_id FROM artifact_identities WHERE scope = %s AND dataset_epoch = %s "
                       "AND artifact_sha256 = %s", (scope, epoch, sha)).fetchone()
    return str(row[0]) if row else None


def _repeat(conn, *, actor: str, scope: str, idempotency_key: str, request_sha: str, sha: str, channel: str,
            filename: str | None, request_id: str) -> Accepted | None:
    """These bytes already reached a case in this scope and epoch: record the delivery on that case and answer with
    its logical case (itself, or the case it proved to repeat). The idempotency record keeps that answer for replays.
    None when no case in the current epoch has these bytes (a reset retired the one seen before the lock)."""
    try:
        with conn.transaction():
            lock_shared(conn)
            first = _artifact_case(conn, scope, _epoch(conn), sha)
            if first is None:
                return None
            ident = conn.execute("SELECT role, logical_case_id FROM case_identities WHERE case_id = %s",
                                 (first,)).fetchone()
            target = str(ident[1]) if ident and ident[0] == "repeat" else first
            conn.execute("INSERT INTO deliveries (case_id, artifact_sha256, kind, channel, submitted_by, "
                         "idempotency_key, filename, request_id) "
                         "VALUES (%s, %s, 'repeat_artifact', %s, %s, %s, %s, %s)",
                         (first, sha, channel, actor, idempotency_key, filename, request_id))
            conn.execute("INSERT INTO intake_requests (submitted_by, idempotency_key, request_sha256, case_id) "
                         "VALUES (%s, %s, %s, %s)", (actor, idempotency_key, request_sha, target))
    except psycopg.errors.UniqueViolation:
        prior = _prior(conn, actor, idempotency_key, request_sha)
        if prior:
            return prior
        raise
    return Accepted(target, replayed=False, repeat_of=first)


def _prior(conn, actor: str, idempotency_key: str, request_sha: str) -> Accepted | None:
    row = conn.execute("SELECT request_sha256, case_id FROM intake_requests "
                       "WHERE submitted_by = %s AND idempotency_key = %s", (actor, idempotency_key)).fetchone()
    if row is None:
        return None
    if row[0] != request_sha:
        raise IntakeRejected(409, "IDEMPOTENCY_KEY_REUSED",
                             "This idempotency key was already used for different content. Use a new key.")
    return Accepted(str(row[1]), replayed=True)


def get_case(database_url: str, case_id: str, scope: str) -> dict | None:
    """The case, or None when it does not exist in the caller's scope: a guessed ID from elsewhere looks absent."""
    with psycopg.connect(database_url) as conn:
        case = conn.execute("SELECT id, channel, status, submitted_by, received_at, dataset_epoch FROM cases "
                            "WHERE id = %s AND scope = %s", (case_id, scope)).fetchone()
        if case is None:
            return None
        artifacts = conn.execute(
            "SELECT ca.position, ca.filename, ca.delivery, a.sha256, a.size_bytes, a.media_type, "
            "a.pages FROM case_artifacts ca JOIN artifacts a ON a.sha256 = ca.artifact_sha256 "
            "WHERE ca.case_id = %s ORDER BY ca.position", (case_id,)).fetchall()
        jobs = conn.execute("SELECT kind, state, attempts, hold_reason, resumes FROM jobs WHERE case_id = %s "
                            "ORDER BY id", (case_id,)).fetchall()
        result = conn.execute(
            "SELECT status, hold_reason, model, effort, prompt_version, schema_version, parser_version, input_hash, "
            "budget_version, draft, exceptions, values_checked, created_at FROM extraction_results "
            "WHERE case_id = %s ORDER BY id DESC LIMIT 1", (case_id,)).fetchone()
        spend = conn.execute("SELECT spent_usd, calls_sent FROM case_spend WHERE case_id = %s", (case_id,)).fetchone()
        # Deliveries of this case and of the cases that proved to repeat it (RC1-745, AT-14).
        deliveries = conn.execute(
            "SELECT d.case_id, d.artifact_sha256, d.kind, d.channel, d.submitted_by, d.filename, d.received_at "
            "FROM deliveries d WHERE d.case_id = %s OR d.case_id IN (SELECT case_id FROM case_identities "
            "WHERE logical_case_id = %s AND role = 'repeat') ORDER BY d.received_at, d.id",
            (case_id, case_id)).fetchall()
        revision = conn.execute(
            "SELECT number, kind, payload, payload_sha256, rule_versions, created_by, reason, created_at "
            "FROM revisions WHERE case_id = %s ORDER BY number DESC LIMIT 1", (case_id,)).fetchone()
        # The latest validation of the current revision (RC1-744); None while that revision awaits validation.
        report = conn.execute(
            "SELECT r.id, rv.number, r.ruleset_version, r.validated_at, r.complete, r.approvable, r.report "
            "FROM validation_reports r JOIN revisions rv ON rv.id = r.revision_id WHERE r.case_id = %s "
            "AND rv.number = (SELECT max(number) FROM revisions WHERE case_id = %s) ORDER BY r.id DESC LIMIT 1",
            (case_id, case_id)).fetchone()
    with connect(database_url) as conn:
        ident = identity_summary(conn, case_id)
        # An unlocked reading for display (RC1-746): approval itself re-checks under the locks (RC1-747).
        readiness = approval_readiness(conn, case_id, lock=False).to_json()
        readiness.pop("checked_at")
        history = exception_history(conn, case_id)
        rejection = rejection_summary(conn, case_id)
        # The case's dataset epoch (RC1-774): pending until its reset seeds the ERP; retired or superseded after a
        # later reset, when the case stays readable but can never be approved.
        dataset = {"epoch": case[5], "status": epoch_status(conn, case[5])}
    blockers = [{**e, "source": "validation"} for e in (report[6]["exceptions"] if report else [])
                if e["severity"] == "blocking"]
    blockers += [{**b, "source": "identity"} for b in (ident or {}).get("blockers", [])]
    return {
        "case_id": str(case[0]), "channel": case[1], "status": case[2], "submitted_by": case[3],
        "received_at": case[4].isoformat(), "dataset": dataset,
        # Object keys are internal (RC1-762): a client names an original by its SHA-256 and gets a presigned link.
        "artifacts": [{"position": a[0], "filename": a[1], "delivery": a[2], "sha256": a[3].strip(),
                       "size_bytes": a[4], "media_type": a[5], "pages": a[6]} for a in artifacts],
        "jobs": [{"kind": j[0], "state": j[1], "attempts": j[2], "hold_reason": j[3], "resumes": j[4]} for j in jobs],
        "extraction": None if result is None else {
            "status": result[0], "hold_reason": result[1],
            "versions": {"model": result[2], "effort": result[3], "prompt": result[4], "schema": result[5],
                         "parser": result[6], "input_hash": result[7].strip(), "budget": result[8]},
            "draft": result[9], "exceptions": result[10], "values_checked": result[11],
            "at": result[12].isoformat()},
        "revision": None if revision is None else {
            "number": revision[0], "kind": revision[1], "payload_sha256": revision[3].strip(),
            # The revision's own extracted draft (RC1-760): the screen derives its views from this revision, never
            # from the latest extraction.
            "draft": revision[2]["draft"],
            "resolution": revision[2]["resolution"], "selections": revision[2]["selections"],
            "corrections": revision[2].get("corrections", []), "acceptances": revision[2].get("acceptances", []),
            "line_edits": revision[2].get("line_edits", []),
            "rule_versions": revision[4], "created_by": revision[5], "reason": revision[6],
            "at": revision[7].isoformat()},
        "validation": None if report is None else {
            "report_id": report[0], "revision": report[1], "ruleset_version": report[2],
            "validated_at": report[3].isoformat(), "complete": report[4], "approvable": report[5],
            "facts": report[6]["facts"], "exceptions": report[6]["exceptions"], "warnings": report[6]["warnings"],
            "order": report[6]["order"], "checks": report[6]["checks"]},
        "deliveries": [{"case_id": str(d[0]), "artifact_sha256": d[1].strip(), "kind": d[2], "channel": d[3],
                        "submitted_by": d[4], "filename": d[5], "received_at": d[6].isoformat()} for d in deliveries],
        "identity": ident,
        "blockers": blockers,
        "exception_history": history,
        "rejection": rejection,   # RC1-764: who rejected it, why, and what the rejection released
        "approval": readiness,
        "revalidating": readiness["revalidating"],
        "spend": {"spent_usd": str(spend[0] if spend else 0), "calls_sent": spend[1] if spend else 0},
    }
