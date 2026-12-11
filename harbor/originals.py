"""Open an original through a presigned GET URL (RC1-762, ADR 0025).

The client names a case and an artifact SHA-256. The original must be one the case may see: its own, or one an
applied amendment granted it (case_inherited_sources). The object key comes from the database, never the client.

Order inside one transaction: find the original (in the caller's scope) -> take the actor's rate lock -> count the
actor's links in the last minute -> sign (local, no call to the store) -> insert the audit row -> commit. The URL is
returned only after the commit, so a URL never exists without its audit row; if signing or the insert or the commit
fails, the caller gets no URL. The per-actor advisory lock serializes count-and-insert across app instances, so
simultaneous requests cannot all pass the limit.

Authorization is scope plus case.read (checked by the endpoint). Membership is not an extra access boundary inside a
scope (a reader can open any case in it); it keeps the audit and the evidence binding honest: a case only ever
serves originals it actually holds or was granted.
"""

import math
import re
from collections.abc import Callable

from harbor.db import connect
from harbor.storage import LINK_SECONDS, ObjectStore, download_name

RATE_LIMIT = 60          # links per actor ...
RATE_WINDOW_SECONDS = 60  # ... per this many seconds
_LOCK_CLASS = 7620001     # advisory lock namespace: (class, hashtext(actor))
_SHA = re.compile(r"^[0-9a-f]{64}$")

Hook = Callable[[str], None]


class OriginalRefused(Exception):
    def __init__(self, status: int, code: str, message: str, retry_after: int | None = None):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message, self.retry_after = status, code, message, retry_after


def _find(conn, case_id: str, sha256: str, scope: str) -> dict | None:
    """The case's own original with these bytes, else one granted by an applied amendment, else None."""
    own = conn.execute(
        "SELECT ca.case_id AS source_case_id, ca.position, NULL::bigint AS inherited_source_id, 'own' AS via, "
        "a.object_key, a.media_type, a.size_bytes FROM cases c JOIN case_artifacts ca ON ca.case_id = c.id "
        "JOIN artifacts a ON a.sha256 = ca.artifact_sha256 WHERE c.id = %s AND c.scope = %s "
        "AND ca.artifact_sha256 = %s ORDER BY ca.position LIMIT 1", (case_id, scope, sha256)).fetchone()
    if own is not None:
        return own
    return conn.execute(
        "SELECT s.source_case_id, s.position, s.id AS inherited_source_id, 'inherited' AS via, a.object_key, "
        "a.media_type, a.size_bytes FROM cases c JOIN case_inherited_sources s ON s.case_id = c.id "
        "JOIN artifacts a ON a.sha256 = s.artifact_sha256 WHERE c.id = %s AND c.scope = %s "
        "AND s.artifact_sha256 = %s ORDER BY s.id LIMIT 1", (case_id, scope, sha256)).fetchone()


def mint_link(database_url: str, store: ObjectStore, case_id: str, sha256: str, *, scope: str, actor: str,
              request_id: str | None = None, hook: Hook | None = None) -> dict:
    hook = hook or (lambda point: None)
    if not isinstance(sha256, str) or not _SHA.match(sha256):
        raise OriginalRefused(422, "BAD_ARTIFACT", "Name the original by its SHA-256 (64 lowercase hex characters).")
    with connect(database_url) as conn:
        with conn.transaction():
            found = _find(conn, case_id, sha256, scope)
            if found is None:
                # A case outside the scope, an unknown case and an original the case does not hold look the same.
                raise OriginalRefused(404, "NOT_FOUND", "No such original on this case.")
            conn.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (_LOCK_CLASS, actor))
            hook("mint_rate_locked")
            window = conn.execute(
                "SELECT count(*) AS n, min(created_at) AS oldest, clock_timestamp() AS now FROM artifact_access "
                "WHERE actor = %s AND created_at > clock_timestamp() - make_interval(secs => %s)",
                (actor, RATE_WINDOW_SECONDS)).fetchone()
            if window["n"] >= RATE_LIMIT:
                wait = RATE_WINDOW_SECONDS if window["oldest"] is None else (
                    (window["oldest"] - window["now"]).total_seconds() + RATE_WINDOW_SECONDS)
                raise OriginalRefused(429, "RATE_LIMITED", f"At most {RATE_LIMIT} originals a minute. Try again "
                                                           "shortly.", retry_after=max(1, math.ceil(wait)))
            link = store.presign_get(found["object_key"], found["media_type"],
                                     download_name(case_id, found["position"], found["media_type"]))
            hook("mint_signed")
            row = conn.execute(
                "INSERT INTO artifact_access (case_id, scope, actor, artifact_sha256, via, source_case_id, position, "
                "inherited_source_id, signed_at, expires_at, request_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (case_id, scope, actor, sha256, found["via"], found["source_case_id"], found["position"],
                 found["inherited_source_id"], link.signed_at, link.expires_at, request_id)).fetchone()
            hook("mint_before_commit")
    # Committed: only now may the URL leave.
    return {"url": link.url, "signed_at": link.signed_at.isoformat(), "expires_at": link.expires_at.isoformat(),
            "lifetime_seconds": LINK_SECONDS, "sha256": sha256, "media_type": found["media_type"],
            "size_bytes": found["size_bytes"], "via": found["via"], "source_case_id": str(found["source_case_id"]),
            "position": found["position"], "access_id": row["id"]}
