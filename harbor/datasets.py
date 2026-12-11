"""The demo dataset: which sandbox dataset is current; binding it, resetting it, fencing old work (RC1-774, ADR 0031).

**One owner.** One Harbor database owns one sandbox through one scope (`settings.scope`). The chain of
`dataset_events` (migration 0019) is the only record of the current dataset: a root `bind` opens epoch 1, a root
`reset` epoch 2, every later reset its predecessor's epoch + 1. Cases are stamped with the current epoch at intake;
jobs, intents, identities and conflicts take their case's. Nothing ever moves to another epoch.

**Open for approval** means the head event has a `dataset_seedings` row: for a bind, written from its own observation;
for a reset, published only from a recorded SEEDED or ALREADY_CURRENT answer naming its dataset and sandbox, for the
head, under the shared dataset lock, and never once a STALE or RETIRED_FOREVER answer is recorded (that is proof the
dataset can never be current).

**A reset** records the event first (the new epoch retires the old one for every write at that commit), then calls the
sandbox's compare-and-set reset with the event's stored `dataset` and `expect_current`. Each call row commits before the
request and its answer is appended after it, late answers included. Only one reset may be pending; a pending reset with
a negative answer can only be superseded, by an explicit reset that acknowledges what the sandbox now reports.
Completion is manual: the reset's exact retry or a completion request. An exact retry never authorizes a call; a
distinct completion request may authorize the next one, up to MAX_SEED_CALLS per reset.

**Locks.** The dataset lock (advisory 7740001, 0) is taken shared by intake (first), approval and dispatch
authorization (after their row and identity locks) and by the triggers guarding them. Bind and reset take it exclusive
with a try-lock on a 5 s monotonic deadline (`RESET_BUSY` after it, nothing written), so no exclusive waiter ever sits
in the lock queue, and while they hold it they take no other domain lock: they read the chain and the seeding tables,
read intents without locking them (the bind's legacy check), and insert into the dataset tables only.

This is an application-enforced audit record, not a complete audit log (RC1-778, RC1-779 are outstanding).
"""

import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

import httpx
import psycopg
from psycopg.types.json import Jsonb

from harbor.db import connect
from harbor.hashing import sha256_json

log = logging.getLogger("harbor.datasets")

LOCK_NAMESPACE, LOCK_KEY = 7740001, 0
COMPLETION_NAMESPACE = 7740003   # (namespace, reset event id): serializes completion requests for one reset
BUSY_SECONDS = 5.0
BUSY_POLL_SECONDS = 0.05
MAX_SEED_CALLS = 8
POSITIVE = ("SEEDED", "ALREADY_CURRENT")
NEGATIVE = ("STALE", "RETIRED_FOREVER")
TERMINAL_INTENT = ("confirmed", "rejected_no_create")

# Dispatch fencing (harbor.submit_worker): the job's hold reason, and its lookup-only schedule.
FENCED = "DATASET_RETIRED"
LOOKUP_ONLY = "DATASET_RETIRED_LOOKUP_ONLY"

Hook = Callable[[str], None]


def _noop(_: str) -> None:
    pass


class DatasetRefused(Exception):
    def __init__(self, status: int, code: str, message: str, detail: dict | None = None):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message, self.detail = status, code, message, detail


class SandboxUnavailable(Exception):
    pass


# --- the sandbox ---------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Observation:
    sandbox_id: str | None
    current: str | None


@dataclass(frozen=True)
class SeedAnswer:
    classification: str            # SEEDED | ALREADY_CURRENT | STALE | RETIRED_FOREVER | UNKNOWN
    http_status: int | None
    sandbox_id: str | None = None
    current: str | None = None
    response: dict | None = None
    detail: str | None = None


class SandboxControl(Protocol):
    def observe(self) -> Observation: ...

    def seed(self, dataset: str, expect_current: str, owner: str) -> SeedAnswer: ...


_CODES = {"SEEDED": "SEEDED", "ALREADY_CURRENT": "ALREADY_CURRENT", "STALE_RESET": "STALE",
          "RETIRED_FOREVER": "RETIRED_FOREVER"}


def classify_seed(status: int, body: object) -> SeedAnswer:
    """What a compare-and-set answer proves. Only the four contract answers with their status count; anything else
    (403, 5xx, a malformed body) proves nothing about the dataset: UNKNOWN."""
    if not isinstance(body, dict):
        return SeedAnswer("UNKNOWN", status, detail="malformed answer")
    kind = _CODES.get(body.get("code"))
    expected = {"SEEDED": 201, "ALREADY_CURRENT": 200, "STALE": 409, "RETIRED_FOREVER": 409}
    if kind is None or expected[kind] != status:
        code = body.get("error", {}).get("code") if isinstance(body.get("error"), dict) else body.get("code")
        return SeedAnswer("UNKNOWN", status, response=body, detail=f"unexpected answer {status} {code}"[:200])
    sid, cur = body.get("sandbox_id"), body.get("current")
    return SeedAnswer(kind, status, sid if isinstance(sid, str) else None, cur if isinstance(cur, str) else None,
                      body)


class HttpSandboxControl:
    """The sandbox over HTTP: capabilities with the order desk's service token, the compare-and-set reset with the
    reset-only token. Never the sandbox's admin token (ADR 0012)."""

    def __init__(self, base_url: str, api_token: str, reset_token: str, *, timeout: float = 30.0,
                 client: httpx.Client | None = None):
        self.http = client or httpx.Client(base_url=base_url, timeout=timeout)
        self.api_token, self.reset_token = api_token, reset_token

    def observe(self) -> Observation:
        try:
            r = self.http.get("/v1/capabilities", headers={"Authorization": f"Bearer {self.api_token}"})
            r.raise_for_status()
            body = r.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SandboxUnavailable(f"capabilities: {type(exc).__name__}") from exc
        return Observation(body.get("sandbox_id"), body.get("dataset"))

    def seed(self, dataset: str, expect_current: str, owner: str) -> SeedAnswer:
        try:
            r = self.http.post("/admin/datasets", json={"dataset": dataset, "expect_current": expect_current,
                                                        "owner": owner},
                               headers={"Authorization": f"Bearer {self.reset_token}"})
        except httpx.TimeoutException as exc:
            return SeedAnswer("UNKNOWN", None, detail=f"timeout: {type(exc).__name__}")
        except httpx.TransportError as exc:
            return SeedAnswer("UNKNOWN", None, detail=f"transport: {type(exc).__name__}")
        try:
            body = r.json()
        except ValueError:
            return SeedAnswer("UNKNOWN", r.status_code, detail="not JSON")
        return classify_seed(r.status_code, body)


def owner_of(scope: str) -> str:
    return f"harbor:{scope}"


# --- locks and reads -------------------------------------------------------------------------------------------------

def lock_shared(conn: psycopg.Connection) -> None:
    """The dataset lock, shared, held to commit. Intake takes it first; approval and dispatch after their row and
    identity locks (ADR 0031 section 9)."""
    conn.execute("SELECT pg_advisory_xact_lock_shared(%s, %s)", (LOCK_NAMESPACE, LOCK_KEY))


def _lock_exclusive(conn: psycopg.Connection, clock: Callable[[], float], sleep: Callable[[float], None]) -> None:
    """Try-lock until a monotonic deadline. Never waits in the lock queue, so no shared requester queues behind it."""
    deadline = clock() + BUSY_SECONDS
    while not conn.execute("SELECT pg_try_advisory_xact_lock(%s, %s) AS ok",
                           (LOCK_NAMESPACE, LOCK_KEY)).fetchone()["ok"]:
        if clock() >= deadline:
            raise DatasetRefused(409, "RESET_BUSY", "The dataset is in use; nothing was recorded. Try again.")
        sleep(BUSY_POLL_SECONDS)


def head(conn: psycopg.Connection) -> dict | None:
    return conn.execute("SELECT * FROM dataset_events ORDER BY seq DESC LIMIT 1").fetchone()


def current_epoch(conn: psycopg.Connection) -> int:
    h = head(conn)
    return 1 if h is None else h["epoch"]


def _seeding(conn: psycopg.Connection, event_id: int) -> dict | None:
    return conn.execute("SELECT * FROM dataset_seedings WHERE event_id = %s", (event_id,)).fetchone()


def open_epoch(conn: psycopg.Connection) -> dict | None:
    """The epoch open for approval: the head, once its seeding row exists. None otherwise."""
    return conn.execute("SELECT * FROM dataset_open()").fetchone() if head(conn) else None


def _refuted(conn: psycopg.Connection, event_id: int) -> bool:
    return conn.execute("SELECT dataset_event_refuted(%s) AS r", (event_id,)).fetchone()["r"]


def retired_by(conn: psycopg.Connection, epoch: int) -> int | None:
    """The event that retired `epoch`, if one has: the event opening epoch + 1."""
    row = conn.execute("SELECT id FROM dataset_events WHERE epoch = %s", (epoch + 1,)).fetchone()
    return None if row is None else row["id"]


def epoch_status(conn: psycopg.Connection, epoch: int) -> str:
    """open | pending (its reset is not seeded) | unbound (nothing bound yet) | retired | superseded."""
    h = head(conn)
    if h is None:
        return "unbound" if epoch == 1 else "retired"
    if epoch == h["epoch"]:
        return "open" if _seeding(conn, h["id"]) else "pending"
    if epoch < h["epoch"]:
        ev = conn.execute("SELECT id FROM dataset_events WHERE epoch = %s", (epoch,)).fetchone()
        if ev is not None and _seeding(conn, ev["id"]) is None and epoch > 1:
            return "superseded"
        return "retired"
    return "unknown"


def dispatch_fence(conn: psycopg.Connection, intent: dict) -> int | None:
    """Inside the transaction that would authorize a dispatch, holding job, intent, case and identity, before the
    pause check: take the dataset lock shared (held to commit) and return the event that retired the intent's epoch,
    or None while its epoch is current."""
    lock_shared(conn)
    if intent["dataset_epoch"] == current_epoch(conn):
        return None
    return retired_by(conn, intent["dataset_epoch"])


def approval_refusal(conn: psycopg.Connection, *, scope: str, epoch: int, facts_dataset: str | None) -> tuple | None:
    """ADR 0031 section 6, under the shared dataset lock (the caller takes it). (code, message, detail) or None."""
    h = head(conn)
    if h is not None and scope != h["scope"]:
        return ("DATASET_NOT_OWNED", "This scope does not own the demo dataset; nothing here can be approved.",
                {"owner_scope": h["scope"]})
    if h is None:
        return ("DATASET_UNBOUND", "No ERP dataset is bound yet: an administrator binds it before anything can be "
                "approved.", {})
    if epoch != h["epoch"]:
        status = epoch_status(conn, epoch)
        return ("DATASET_RETIRED", "This case belongs to a dataset that was reset; it can no longer be approved. "
                "Send the order again (with a new intake request) to start a case in the current dataset.",
                {"case_epoch": epoch, "current_epoch": h["epoch"], "epoch_status": status,
                 "retired_by": retired_by(conn, epoch)})
    if _seeding(conn, h["id"]) is None:
        return ("DATASET_SEEDING_PENDING", "The dataset reset has not finished seeding the ERP; approval waits for "
                "it.", {"event_id": h["id"], "epoch": h["epoch"]})
    if facts_dataset != h["dataset"]:
        return ("DATASET_MISMATCH", "The ERP facts were read from another dataset than the current one: "
                "revalidate.", {"facts_dataset": facts_dataset, "dataset": h["dataset"]})
    return None


# --- requests ---------------------------------------------------------------------------------------------------------

def _check(reason: str, client_request_id: str) -> str:
    if not 8 <= len(client_request_id) <= 200:
        raise DatasetRefused(422, "INVALID_REQUEST", "client_request_id must be 8-200 characters.")
    reason = reason.strip()
    if not 3 <= len(reason) <= 500:
        raise DatasetRefused(422, "REASON_REQUIRED", "Say why (3-500 characters).")
    return reason


def _owner_check(scope: str, owner_scope: str) -> None:
    if scope != owner_scope:
        raise DatasetRefused(403, "NOT_DATASET_OWNER", "Only the scope that owns the demo dataset may bind or reset "
                             "it.", {"owner_scope": owner_scope})


def _prior(conn: psycopg.Connection, actor: str, client_request_id: str, fp: str) -> dict | None:
    prior = conn.execute("SELECT * FROM dataset_requests WHERE actor = %s AND client_request_id = %s",
                         (actor, client_request_id)).fetchone()
    if prior is not None and prior["fingerprint"].strip() != fp:
        raise DatasetRefused(409, "REQUEST_ID_REUSED", "This request id was already used for another request.")
    return prior


def _request(conn: psycopg.Connection, *, actor: str, client_request_id: str, action: str, fp: str, scope: str,
             reason: str, request_id: str | None, target_event: int | None = None) -> int:
    return conn.execute(
        "INSERT INTO dataset_requests (actor, client_request_id, action, fingerprint, scope, reason, request_id, "
        "target_event) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (actor, client_request_id, action, fp, scope, reason, request_id, target_event)).fetchone()["id"]


def _observe(control: SandboxControl) -> Observation:
    try:
        obs = control.observe()
    except SandboxUnavailable as exc:
        raise DatasetRefused(503, "SANDBOX_UNAVAILABLE", "The sandbox did not answer; nothing was recorded.",
                             {"detail": str(exc)}) from exc
    if not obs.sandbox_id or not obs.current:
        raise DatasetRefused(503, "SANDBOX_UNAVAILABLE", "The sandbox did not state its identity and current "
                             "dataset; nothing was recorded.")
    return obs


def new_dataset_id() -> str:
    return f"harbor-v1-{datetime.now(UTC):%Y%m%d}-{uuid.uuid4().hex[:12]}"


# --- views ------------------------------------------------------------------------------------------------------------

def _calls(conn: psycopg.Connection, event_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT c.id, c.call_no, c.request, c.created_at, a.classification, a.http_status, a.current_dataset, "
        "a.sandbox_id, a.detail, a.created_at AS answered_at FROM dataset_seed_calls c "
        "LEFT JOIN dataset_seed_answers a ON a.call_id = c.id WHERE c.event_id = %s ORDER BY c.call_no",
        (event_id,)).fetchall()
    return [{"call_no": r["call_no"], "request": r["request"], "sent_at": r["created_at"].isoformat(),
             "answer": None if r["classification"] is None else {
                 "classification": r["classification"], "http_status": r["http_status"],
                 "current": r["current_dataset"], "sandbox_id": r["sandbox_id"], "detail": r["detail"],
                 "at": r["answered_at"].isoformat()}} for r in rows]


def event_view(conn: psycopg.Connection, e: dict) -> dict:
    req = conn.execute("SELECT * FROM dataset_requests WHERE id = %s", (e["request"],)).fetchone()
    seeding = _seeding(conn, e["id"])
    h = head(conn)
    if seeding is not None:
        status = "open" if h["id"] == e["id"] else "retired"
    elif h["id"] == e["id"]:
        status = "refuted" if _refuted(conn, e["id"]) else "pending"
    else:
        status = "superseded"
    return {"id": e["id"], "seq": e["seq"], "kind": e["kind"], "epoch": e["epoch"], "dataset": e["dataset"],
            "sandbox_id": e["sandbox_id"], "expect_current": e["expect_current"], "supersedes": e["supersedes"],
            "divergence": e["divergence"], "legacy_intents": e["legacy_intents"], "status": status,
            "actor": req["actor"], "reason": req["reason"], "client_request_id": req["client_request_id"],
            "created_at": e["created_at"].isoformat(),
            "opened_at": None if seeding is None else seeding["created_at"].isoformat(),
            "calls": _calls(conn, e["id"]) if e["kind"] == "reset" else []}


def _summary(conn: psycopg.Connection) -> dict:
    h = head(conn)
    opened = open_epoch(conn)
    return {"bound": h is not None, "current_epoch": current_epoch(conn),
            "open": None if opened is None else {"epoch": opened["epoch"], "dataset": opened["dataset"]},
            "head": None if h is None else event_view(conn, h)}


def state(database_url: str, control: SandboxControl | None = None) -> dict:
    """The chain's head and, when the sandbox answers, what it says is current (a divergence shows here)."""
    with connect(database_url) as conn:
        out = _summary(conn)
    if control is not None:
        try:
            obs = control.observe()
            out["sandbox"] = {"sandbox_id": obs.sandbox_id, "current": obs.current}
        except SandboxUnavailable as exc:
            out["sandbox"] = {"error": str(exc)}
    return out


# --- bind -------------------------------------------------------------------------------------------------------------

def bind(database_url: str, control: SandboxControl, *, scope: str, owner_scope: str, actor: str, reason: str,
         client_request_id: str, request_id: str | None = None, hook: Hook = _noop,
         clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> tuple[int, dict]:
    """Bind epoch 1 to the sandbox's current dataset (ADR 0031 section 3). Only while the chain is empty, and only if
    every open epoch-1 intent names that dataset; otherwise nothing is written and a root reset reconciles."""
    reason = _check(reason, client_request_id)
    _owner_check(scope, owner_scope)
    fp = sha256_json({"action": "bind", "scope": scope, "reason": reason})
    with connect(database_url) as conn:
        prior = _prior(conn, actor, client_request_id, fp)
        if prior is not None:
            return 200, {"outcome": "replayed", "state": _summary(conn)}
    obs = _observe(control)
    with connect(database_url) as conn:
        try:
            with conn.transaction():
                _lock_exclusive(conn, clock, sleep)
                if _prior(conn, actor, client_request_id, fp) is not None:
                    return 200, {"outcome": "replayed", "state": _summary(conn)}
                if head(conn) is not None:
                    raise DatasetRefused(409, "ALREADY_BOUND", "A dataset is already bound; reset to change it.",
                                         {"state": _summary(conn)})
                open_legacy = conn.execute(
                    "SELECT id, case_id, dataset, status FROM submission_intents WHERE dataset_epoch = 1 "
                    "AND status <> ALL(%s) ORDER BY created_at", (list(TERMINAL_INTENT),)).fetchall()
                bad = [r for r in open_legacy if r["dataset"] != obs.current]
                if bad:
                    raise DatasetRefused(409, "LEGACY_DATASET_INCONSISTENT",
                                         "Open submissions name another dataset than the sandbox's current one. "
                                         "Nothing was bound; reconcile with a reset (acknowledging the sandbox's "
                                         "current dataset), which fences them.",
                                         {"observed": obs.current, "intents": [
                                             {"intent_id": str(r["id"]), "case_id": str(r["case_id"]),
                                              "dataset": r["dataset"], "status": r["status"]} for r in bad]})
                req = _request(conn, actor=actor, client_request_id=client_request_id, action="bind", fp=fp,
                               scope=scope, reason=reason, request_id=request_id)
                ev = conn.execute(
                    "INSERT INTO dataset_events (seq, kind, epoch, scope, sandbox_id, dataset, observed_current, "
                    "legacy_intents, request) VALUES (1, 'bind', 1, %s, %s, %s, %s, %s, %s) RETURNING *",
                    (scope, obs.sandbox_id, obs.current, obs.current, len(open_legacy), req)).fetchone()
                conn.execute("INSERT INTO dataset_seedings (event_id, epoch, dataset, sandbox_id, published_by) "
                             "VALUES (%s, 1, %s, %s, %s)", (ev["id"], ev["dataset"], ev["sandbox_id"], req))
                hook("locked")
        except psycopg.errors.UniqueViolation:
            if _prior(conn, actor, client_request_id, fp) is not None:
                return 200, {"outcome": "replayed", "state": _summary(conn)}
            raise DatasetRefused(409, "ALREADY_BOUND", "A dataset was bound meanwhile.") from None
        log.warning("dataset bound: epoch 1 -> %s (sandbox %s) by %s", ev["dataset"], ev["sandbox_id"], actor)
        return 201, {"outcome": "bound", "event": event_view(conn, ev), "state": _summary(conn)}


# --- reset ------------------------------------------------------------------------------------------------------------

def reset(database_url: str, control: SandboxControl, *, scope: str, owner_scope: str, actor: str, reason: str,
          client_request_id: str, acknowledge_current: str | None = None, supersedes: int | None = None,
          request_id: str | None = None, hook: Hook = _noop, clock: Callable[[], float] = time.monotonic,
          sleep: Callable[[float], None] = time.sleep) -> tuple[int, dict]:
    """Record a reset, then make its first seeding call (ADR 0031 section 4). 201 when the new epoch opened, 202 when
    it is recorded and pending, 200 for an exact replay (no new call)."""
    reason = _check(reason, client_request_id)
    _owner_check(scope, owner_scope)
    fp = sha256_json({"action": "reset", "scope": scope, "reason": reason, "acknowledge_current": acknowledge_current,
                      "supersedes": supersedes})
    with connect(database_url) as conn:
        prior = _prior(conn, actor, client_request_id, fp)
    if prior is not None:
        return _replay(database_url, prior, hook)
    obs = _observe(control)
    if acknowledge_current is not None and acknowledge_current != obs.current:
        raise DatasetRefused(409, "SANDBOX_DIVERGED", "The sandbox's current dataset is not the one acknowledged; "
                             "nothing was recorded.", {"observed": obs.current, "acknowledged": acknowledge_current})
    with connect(database_url) as conn:
        try:
            with conn.transaction():
                _lock_exclusive(conn, clock, sleep)
                prior = _prior(conn, actor, client_request_id, fp)
                if prior is None:
                    ev, call = _record_reset(conn, obs, scope=scope, actor=actor, reason=reason, fp=fp,
                                             client_request_id=client_request_id, request_id=request_id,
                                             acknowledge_current=acknowledge_current, supersedes=supersedes)
                    hook("locked")
        except psycopg.errors.UniqueViolation:
            prior = _prior(conn, actor, client_request_id, fp)
            if prior is None:
                raise
    if prior is not None:
        return _replay(database_url, prior, hook)
    log.warning("dataset reset recorded: event %s epoch %s -> %s (expect %s) by %s", ev["id"], ev["epoch"],
                ev["dataset"], ev["expect_current"], actor)
    hook("recorded")
    _send(database_url, control, ev, call, hook)
    return _result(database_url, ev["id"], call["request"], "reset")


def _record_reset(conn: psycopg.Connection, obs: Observation, *, scope: str, actor: str, reason: str, fp: str,
                  client_request_id: str, request_id: str | None, acknowledge_current: str | None,
                  supersedes: int | None) -> tuple[dict, dict]:
    """Holding the exclusive dataset lock: the checks of ADR 0031 section 4.1, then the event and call 1."""
    h = head(conn)
    if h is not None and scope != h["scope"]:
        raise DatasetRefused(403, "NOT_DATASET_OWNER", "Only the scope that owns the demo dataset may reset it.",
                             {"owner_scope": h["scope"]})
    if h is not None and obs.sandbox_id != h["sandbox_id"]:
        raise DatasetRefused(409, "SANDBOX_MISMATCH", "The sandbox at the configured address is not the one this "
                             "dataset is bound to; nothing was sent or recorded.",
                             {"bound": h["sandbox_id"], "observed": obs.sandbox_id})
    divergence = None
    if h is None:   # a root reset: the reconciliation of an unbound or inconsistent epoch 1
        if acknowledge_current != obs.current:
            raise DatasetRefused(409, "SANDBOX_DIVERGED", "Nothing is bound yet: acknowledge the sandbox's current "
                                 "dataset to reset from it.", {"bound": None, "observed": obs.current})
        divergence = {"bound": None, "observed": obs.current}
    else:
        pending = _seeding(conn, h["id"]) is None
        if supersedes is not None:
            if supersedes != h["id"] or not pending or not _refuted(conn, h["id"]):
                raise DatasetRefused(409, "SUPERSEDE_REFUSED", "Only the pending reset at the head, after the sandbox "
                                     "answered that its dataset was not seeded, may be superseded.",
                                     {"head": event_view(conn, h)})
            if acknowledge_current != obs.current:
                raise DatasetRefused(409, "SANDBOX_DIVERGED", "Acknowledge the sandbox's current dataset to "
                                     "supersede.", {"observed": obs.current})
            divergence = {"bound": h["dataset"], "observed": obs.current}
        elif pending:
            raise DatasetRefused(409, "RESET_PENDING", "A reset is still pending: complete it, or supersede it once "
                                 "the sandbox refuses it.", {"head": event_view(conn, h)})
        elif obs.current != h["dataset"]:
            if acknowledge_current != obs.current:
                raise DatasetRefused(409, "SANDBOX_DIVERGED", "The sandbox's current dataset is not the bound one. "
                                     "Acknowledge it to reset from it.",
                                     {"bound": h["dataset"], "observed": obs.current})
            divergence = {"bound": h["dataset"], "observed": obs.current}
    req = _request(conn, actor=actor, client_request_id=client_request_id, action="reset", fp=fp, scope=scope,
                   reason=reason, request_id=request_id)
    seq = 1 if h is None else h["seq"] + 1
    epoch = 2 if h is None else h["epoch"] + 1
    ev = conn.execute(
        "INSERT INTO dataset_events (seq, kind, epoch, follows, follows_seq, follows_epoch, supersedes, scope, "
        "sandbox_id, dataset, expect_current, observed_current, divergence, request) "
        "VALUES (%s, 'reset', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
        (seq, epoch, None if h is None else h["id"], None if h is None else h["seq"],
         None if h is None else h["epoch"], supersedes, scope, obs.sandbox_id, new_dataset_id(), obs.current,
         obs.current, Jsonb(divergence) if divergence else None, req)).fetchone()
    call = _insert_call(conn, ev, req, 1)
    return ev, call


def _insert_call(conn: psycopg.Connection, ev: dict, request: int, call_no: int) -> dict:
    return conn.execute(
        "INSERT INTO dataset_seed_calls (event_id, call_no, request, dataset, expect_current, owner) "
        "VALUES (%s, %s, %s, %s, %s, %s) RETURNING *",
        (ev["id"], call_no, request, ev["dataset"], ev["expect_current"], owner_of(ev["scope"]))).fetchone()


def _send(database_url: str, control: SandboxControl, ev: dict, call: dict, hook: Hook) -> None:
    """One committed call (its caller checked the sandbox's identity just before recording it): send the stored
    values, record the answer, publish."""
    hook("sending")
    answer = control.seed(call["dataset"], call["expect_current"], call["owner"])
    hook("answered")
    with connect(database_url) as conn, conn.transaction():
        conn.execute(
            "INSERT INTO dataset_seed_answers (call_id, event_id, classification, http_status, sandbox_id, "
            "current_dataset, response, detail) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (call_id) DO NOTHING",
            (call["id"], ev["id"], answer.classification, answer.http_status, answer.sandbox_id, answer.current,
             Jsonb(answer.response) if answer.response is not None else None, answer.detail))
    log.warning("reset %s call %s: %s (sandbox current %s)", ev["id"], call["call_no"], answer.classification,
                answer.current)
    hook("recorded_answer")
    _publish(database_url, ev["id"], call["request"], hook)


def _publish(database_url: str, event_id: int, published_by: int, hook: Hook = _noop) -> bool:
    """Open the epoch if every rule allows it (ADR 0031 section 4.3), under the shared dataset lock. True if open."""
    with connect(database_url) as conn, conn.transaction():
        lock_shared(conn)
        hook("publishing")
        if _seeding(conn, event_id) is not None:
            return True
        ev = conn.execute("SELECT * FROM dataset_events WHERE id = %s", (event_id,)).fetchone()
        h = head(conn)
        if h["id"] != event_id or _refuted(conn, event_id):
            return False
        answer = conn.execute(
            "SELECT call_id FROM dataset_seed_answers WHERE event_id = %s AND classification = ANY(%s) "
            "AND current_dataset = %s AND sandbox_id = %s ORDER BY call_id LIMIT 1",
            (event_id, list(POSITIVE), ev["dataset"], ev["sandbox_id"])).fetchone()
        if answer is None:
            return False
        if conn.execute("SELECT 1 FROM dataset_seedings WHERE published_by = %s", (published_by,)).fetchone():
            return False
        hook("gate_checked")
        # Publishers share the lock, so two can pass every check above (a reset's answer, a completion, an exact
        # retry). The gate's keys let one insert win; the other finds that row and reports the epoch open.
        try:
            with conn.transaction():
                conn.execute("INSERT INTO dataset_seedings (event_id, epoch, dataset, sandbox_id, answer_call, "
                             "published_by) VALUES (%s, %s, %s, %s, %s, %s)",
                             (event_id, ev["epoch"], ev["dataset"], ev["sandbox_id"], answer["call_id"],
                              published_by))
        except psycopg.errors.UniqueViolation:
            if _seeding(conn, event_id) is None:
                raise
            return True
    log.warning("dataset epoch %s open: %s", ev["epoch"], ev["dataset"])
    return True


def _result(database_url: str, event_id: int, request: int, outcome: str,
            status: int | None = None) -> tuple[int, dict]:
    with connect(database_url) as conn:
        ev = conn.execute("SELECT * FROM dataset_events WHERE id = %s", (event_id,)).fetchone()
        view = event_view(conn, ev)
        mine = next((c for c in view["calls"] if c["request"] == request), None)
        out = {"outcome": outcome, "event": view, "call": mine, "state": _summary(conn)}
    return (status or (201 if view["status"] == "open" else 202)), out


def _replay(database_url: str, prior: dict, hook: Hook) -> tuple[int, dict]:
    """An exact retry: never a new call. It may publish the gate from answers already recorded."""
    if prior["action"] == "complete":
        event_id = prior["target_event"]   # stored with the request: it may own no call and no seeding row
    else:
        with connect(database_url) as conn:
            event_id = conn.execute("SELECT id FROM dataset_events WHERE request = %s",
                                    (prior["id"],)).fetchone()["id"]
    _publish(database_url, event_id, prior["id"], hook)
    return _result(database_url, event_id, prior["id"], "replayed", 200)


# --- completion -------------------------------------------------------------------------------------------------------

def complete(database_url: str, control: SandboxControl, event_id: int, *, scope: str, owner_scope: str, actor: str,
             reason: str, client_request_id: str, request_id: str | None = None,
             hook: Hook = _noop) -> tuple[int, dict]:
    """A distinct completion request for the pending head (ADR 0031 section 4.3): publish the gate from a recorded
    positive answer, or authorize the next call with the stored values. An exact retry authorizes nothing."""
    reason = _check(reason, client_request_id)
    _owner_check(scope, owner_scope)
    fp = sha256_json({"action": "complete", "scope": scope, "event_id": event_id, "reason": reason})
    with connect(database_url) as conn:
        prior = _prior(conn, actor, client_request_id, fp)
    if prior is not None:
        return _replay(database_url, prior, hook)
    obs = _observe(control)
    with connect(database_url) as conn:
        try:
            with conn.transaction():
                # One completion at a time per reset (ADR 0031 section 4.3): the budget check and the call number
                # are read after this lock, so two distinct requests never choose the same call.
                conn.execute("SELECT pg_advisory_xact_lock(%s, %s::int)", (COMPLETION_NAMESPACE, event_id))
                hook("completion_locked")
                ev = conn.execute("SELECT * FROM dataset_events WHERE id = %s", (event_id,)).fetchone()
                if ev is None or ev["kind"] != "reset":
                    raise DatasetRefused(404, "NO_SUCH_RESET", "No such reset.")
                if ev["scope"] != scope:
                    raise DatasetRefused(403, "NOT_DATASET_OWNER", "Only the scope that owns the demo dataset may "
                                         "complete its reset.", {"owner_scope": ev["scope"]})
                h = head(conn)
                if h["id"] != event_id or _seeding(conn, event_id) is not None:
                    raise DatasetRefused(409, "NOT_PENDING", "This reset is not the pending head: nothing to "
                                         "complete.", {"event": event_view(conn, ev)})
                if _refuted(conn, event_id):
                    raise DatasetRefused(409, "RESET_REFUTED", "The sandbox answered that this reset's dataset was "
                                         "not seeded: supersede it.", {"event": event_view(conn, ev)})
                if obs.sandbox_id != ev["sandbox_id"]:
                    raise DatasetRefused(409, "SANDBOX_MISMATCH", "The sandbox at the configured address is not the "
                                         "bound one; nothing was sent or recorded.",
                                         {"bound": ev["sandbox_id"], "observed": obs.sandbox_id})
                positive = conn.execute("SELECT 1 FROM dataset_seed_answers WHERE event_id = %s "
                                        "AND classification = ANY(%s)", (event_id, list(POSITIVE))).fetchone()
                n = conn.execute("SELECT count(*) AS n FROM dataset_seed_calls WHERE event_id = %s",
                                 (event_id,)).fetchone()["n"]
                if positive is None and n >= MAX_SEED_CALLS:
                    raise DatasetRefused(409, "SEED_CALLS_EXHAUSTED", f"This reset has made {n} calls; supersede it "
                                         "once the sandbox refuses it, or restore the sandbox's write isolation and "
                                         "investigate.", {"event": event_view(conn, ev)})
                req = _request(conn, actor=actor, client_request_id=client_request_id, action="complete", fp=fp,
                               scope=scope, reason=reason, request_id=request_id, target_event=event_id)
                call = None if positive is not None else _insert_call(conn, ev, req, n + 1)
        except psycopg.errors.UniqueViolation:
            prior = _prior(conn, actor, client_request_id, fp)
            if prior is None:
                raise
            return _replay(database_url, prior, hook)
    if call is None:
        _publish(database_url, event_id, req, hook)
    else:
        _send(database_url, control, ev, call, hook)
    return _result(database_url, event_id, req, "completion")
