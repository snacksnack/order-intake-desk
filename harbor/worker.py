"""Extraction worker (RC1-742, ADR 0004, ADR 0011): claim a queued case, extract a draft, persist the outcome.

    python -m harbor.worker          # poll until stopped (SIGTERM/SIGINT finish the current job first)
    python -m harbor.worker --once   # process at most one job

- **Idle.** With HARBOR_WORKER_WAKE_PORT set, an idle worker stops querying and waits for the API's signal, the next
  scheduled retry or lease expiry, or a safety poll (ADR 0052). Unset, it polls every POLL_SECONDS.

- **Claim.** `FOR UPDATE SKIP LOCKED`, with a lease and a fencing token. A job whose lease expires is reclaimed
  with a new token; the old worker can then neither reserve spend nor write a result. A job claimed
  MAX_CLAIMS times without finishing is held (WORKER_LOST) instead of being retried forever.
- **Parse once.** The parsed document is stored with its parser version and input hash. A resumed job reuses it,
  so the model sees exactly what it saw before and the original is fetched and checked against its SHA-256 once.
- **Spend.** Before a paid call, its worst case is reserved in `model_calls` under a lock on the case, and only if
  the case's spend so far plus that worst case fits the case cap (ADR 0009). After the call the row is settled
  with the actual cost. A crash in between leaves the worst case counted, so a case can never overspend. Spend
  is recorded even by a fenced-out worker: the money is spent either way.
- **Outcome.** Draft, technical hold, over budget or refused is written with its versions and exceptions in one
  transaction that also moves the job and the case. A technical hold is resumable (`resume`), continuing the
  same run against the same case budget.
- **Isolation.** The model call has no tools and sees only this case's document (harbor.extraction.extract).
  Instruction-like text in a document is reported as a DOCUMENT_INSTRUCTION exception and never acted on.
"""

import argparse
import logging
import signal
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from decimal import Decimal

import anthropic
import psycopg
from psycopg.types.json import Jsonb

from harbor import conflict_verify, diagnostics, submit_worker, validation_jobs, wake
from harbor.cost import Budget, load_budget
from harbor.cost_kpi import FINAL_OUTCOMES
from harbor.cost_telemetry import Config, Notify, Sender, record_emission, writer_from_env
from harbor.dates import delivery_cues
from harbor.db import connect
from harbor.dispatch_control import PARKED
from harbor.erp import CapabilityError, ErpAdapter
from harbor.erp_facts import READ_TIMEOUT_SECONDS, ErpFacts
from harbor.extraction.extract import AttemptRecord, ExtractionOutcome, extract
from harbor.extraction.prompt import PROMPT_VERSION
from harbor.extraction.schema import SCHEMA_VERSION
from harbor.hashing import sha256_bytes
from harbor.parsing import PARSER_VERSION, ParsedDocument, RejectedInput, Segment, parse_pdf, parse_text
from harbor.revisions import SERVICE_ACTOR, create_first, reference
from harbor.settings import Settings
from harbor.shipping import split_cues
from harbor.states import transition
from harbor.storage import ObjectStore
from harbor.submission_jobs import StaleClaim
from harbor.validation import FactsSource

log = logging.getLogger("harbor.worker")

LEASE_SECONDS = 300      # renewed before every paid call; two attempts at the client timeout fit inside it
CLIENT_TIMEOUT_S = 120
MAX_CLAIMS = 3           # claims without a finished outcome before the job is held as WORKER_LOST
MAX_RESUMES = 3          # resumes of one technical hold; then it needs technical intervention
POLL_SECONDS = 2
ACTIVE_SECONDS = 30      # with a wake listener: keep polling this long after the last job or signal, then go idle
IDLE_SECONDS = 1800      # the longest idle wait: how late a job can start if its signal was lost
BELL_SECONDS = 0.5       # how often an idle worker looks at its stop flag and bell (in memory, no query)
DUE_GRACE_SECONDS = 60   # work that came due this recently may not have been polled for yet
# The deployment's termination grace (Fly kill_timeout, Kubernetes terminationGracePeriodSeconds) must cover
# the worst bounded in-flight step plus the sender's drain; tests/test_worker_shutdown.py pins this value
# against the real bounds, so changing any of them forces this number to be re-derived (RC1-863).
SHUTDOWN_GRACE_SECONDS = 420

# How an outcome moves the job and the case. Over-budget and refused are final for the model: a person completes
# the draft. A technical hold waits for a resume.
OUTCOME = {
    "draft": ("done", "draft_ready"),
    "technical_hold": ("held", "technical_hold"),
    "over_budget": ("done", "needs_manual"),
    "refused": ("done", "needs_manual"),
}

Hook = Callable[[str], None]


@dataclass(frozen=True)
class Claim:
    job_id: int
    case_id: str
    token: int
    claims: int


class StaleLease(Exception):
    """This worker's lease was taken over; it must not write a result."""


class ResumeRefused(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message = status, code, message


# --- queue ---------------------------------------------------------------------------------------------------------

def claim(conn: psycopg.Connection) -> Claim | None:
    with conn.transaction():
        row = conn.execute(
            "UPDATE jobs SET state = 'running', attempts = attempts + 1, fencing_token = fencing_token + 1, "
            "lease_until = now() + make_interval(secs => %s), updated_at = now() "
            "WHERE id = (SELECT id FROM jobs WHERE kind = 'extract' AND (state = 'queued' "
            "            OR (state = 'running' AND lease_until < now())) "
            "            ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1) "
            "RETURNING id, case_id, fencing_token, attempts", (LEASE_SECONDS,)).fetchone()
        if row is None:
            return None
        transition(conn, row["case_id"], "extracting", actor=SERVICE_ACTOR, reason="extraction claimed",
                   ref={"job_id": row["id"], "fencing_token": row["fencing_token"]})
    return Claim(row["id"], str(row["case_id"]), row["fencing_token"], row["attempts"])


def _fence(conn: psycopg.Connection, c: Claim) -> None:
    """Inside a transaction: lock the job and confirm this claim still owns it."""
    row = conn.execute("SELECT 1 FROM jobs WHERE id = %s AND fencing_token = %s AND state = 'running' FOR UPDATE",
                       (c.job_id, c.token)).fetchone()
    if row is None:
        raise StaleLease(f"job {c.job_id} token {c.token}")


def _hold_without_result(conn: psycopg.Connection, c: Claim, reason: str, case_status: str, job_state: str,
                         budget: Budget | None = None) -> None:
    with conn.transaction():
        _fence(conn, c)
        conn.execute("UPDATE jobs SET state = %s, hold_reason = %s, lease_until = NULL, updated_at = now() "
                     "WHERE id = %s", (job_state, reason, c.job_id))
        transition(conn, c.case_id, case_status, actor=SERVICE_ACTOR, reason=reason, ref={"job_id": c.job_id})
        if budget is not None and case_status == "needs_manual":   # model-final: the cost per intake (ADR 0033)
            record_emission(conn, budget, c.case_id, "needs_manual", pages=0, lines=0)


def resume(database_url: str, case_id: str, actor: str = SERVICE_ACTOR) -> None:
    """Requeue a technical hold. The same run continues against the same case budget."""
    with connect(database_url) as conn, conn.transaction():
        job = conn.execute("SELECT id, state, hold_reason, resumes FROM jobs WHERE case_id = %s AND kind = 'extract' "
                           "FOR UPDATE", (case_id,)).fetchone()
        if job is None:
            raise ResumeRefused(404, "NOT_FOUND", "No such case.")
        if job["state"] == "cancelled":
            raise ResumeRefused(409, "CASE_REJECTED", "This case was rejected; its extraction was cancelled.")
        if job["state"] != "held":
            raise ResumeRefused(409, "NOT_HELD", f"Extraction is {job['state']}, not on technical hold.")
        if job["resumes"] >= MAX_RESUMES:
            raise ResumeRefused(409, "RESUME_LIMIT",
                                f"This case was resumed {job['resumes']} times; it needs technical intervention.")
        conn.execute("UPDATE jobs SET state = 'queued', attempts = 0, resumes = resumes + 1, hold_reason = NULL, "
                     "lease_until = NULL, updated_at = now() WHERE id = %s", (job["id"],))
        transition(conn, case_id, "received", actor=actor, reason="technical hold resumed", ref={"job_id": job["id"]},
                   expect_from=("technical_hold",))


# --- parsed documents ----------------------------------------------------------------------------------------------

def _doc_json(doc: ParsedDocument) -> dict:
    return {"artifact_id": doc.artifact_id, "kind": doc.kind, "sha256": doc.sha256, "metadata": doc.metadata,
            "segments": [asdict(s) for s in doc.segments]}


def _doc_from(d: dict) -> ParsedDocument:
    return ParsedDocument(d["artifact_id"], d["kind"], d["sha256"], [Segment(**s) for s in d["segments"]],
                          d["metadata"])


def _parsed_document(conn: psycopg.Connection, store: ObjectStore, case_id: str) -> ParsedDocument:
    stored = conn.execute("SELECT document, input_hash FROM parsed_documents "
                          "WHERE case_id = %s AND position = 1 AND parser_version = %s",
                          (case_id, PARSER_VERSION)).fetchone()
    if stored:
        doc = _doc_from(stored["document"])
        if doc.input_hash != stored["input_hash"].strip():
            raise RuntimeError(f"stored parse for case {case_id} no longer matches its input hash")
        return doc
    art = conn.execute("SELECT a.sha256, a.object_key, a.media_type FROM case_artifacts ca "
                       "JOIN artifacts a ON a.sha256 = ca.artifact_sha256 WHERE ca.case_id = %s AND ca.position = 1",
                       (case_id,)).fetchone()
    data = store.get(art["object_key"])
    if sha256_bytes(data) != art["sha256"].strip():
        raise RuntimeError(f"original for case {case_id} does not match its SHA-256")
    doc = parse_pdf(data) if art["media_type"] == "application/pdf" else parse_text(data)
    with conn.transaction():
        conn.execute("INSERT INTO parsed_documents (case_id, position, parser_version, input_hash, document) "
                     "VALUES (%s, 1, %s, %s, %s) ON CONFLICT DO NOTHING",
                     (case_id, PARSER_VERSION, doc.input_hash, Jsonb(_doc_json(doc))))
    return doc


# --- spend ---------------------------------------------------------------------------------------------------------

def case_spent(conn: psycopg.Connection, case_id: str) -> Decimal:
    row = conn.execute("SELECT spent_usd FROM case_spend WHERE case_id = %s", (case_id,)).fetchone()
    return Decimal(row["spent_usd"]) if row else Decimal(0)


class SpendGate:
    """Reserve before a paid call, settle after it. Reservations are fenced; settlements are not."""

    def __init__(self, conn: psycopg.Connection, c: Claim, budget: Budget, cap: Decimal, hook: Hook):
        self.conn, self.c, self.budget, self.cap, self.hook = conn, c, budget, cap, hook
        self.pending: int | None = None

    _COLUMNS = ("case_id, job_id, fencing_token, call, state, attempt, model, effort, max_tokens, prompt_version, "
                "schema_version, parser_version, input_hash, budget_version, price_table_version, "
                "counted_prompt_tokens, worst_case_usd, cost_usd, usage, latency_s, stop_reason, result, detail, "
                "thinking_tokens, billing_unknown, settled_at")

    def _insert(self, rec: AttemptRecord, state: str, cost: Decimal | None, outcome: tuple) -> int:
        values = (self.c.case_id, self.c.job_id, self.c.token, "extraction", state, rec.attempt, rec.model,
                  rec.effort, rec.max_tokens, rec.prompt_version, rec.schema_version, rec.parser_version,
                  rec.input_hash, self.budget.doc["budget_version"], rec.price_table_version,
                  rec.counted_prompt_tokens, rec.worst_case_usd, cost, *outcome,
                  rec.thinking_tokens if state == "settled" else None, rec.billing_unknown and state == "settled")
        marks = ", ".join(["%s"] * len(values))
        settled = "now()" if state == "settled" else "NULL"
        return self.conn.execute(f"INSERT INTO model_calls ({self._COLUMNS}) VALUES ({marks}, {settled}) "
                                 "RETURNING id", values).fetchone()["id"]

    def authorize(self, rec: AttemptRecord) -> bool:
        with self.conn.transaction():
            self.conn.execute("SELECT 1 FROM cases WHERE id = %s FOR UPDATE", (self.c.case_id,))
            _fence(self.conn, self.c)
            if case_spent(self.conn, self.c.case_id) + rec.worst_case_usd > self.cap:
                return False
            self.pending = self._insert(rec, "reserved", None, (None, None, None, None, None))
            self.conn.execute("UPDATE jobs SET lease_until = now() + make_interval(secs => %s) WHERE id = %s",
                              (LEASE_SECONDS, self.c.job_id))
        self.hook("reserved")
        return True

    def record(self, rec: AttemptRecord) -> None:
        self.hook("before_settle")
        # Billing unknown (timeout after sending): charge the worst case rather than assume the call was free.
        cost = rec.worst_case_usd if rec.billing_unknown else rec.cost_usd
        detail = rec.detail if not rec.billing_unknown else f"{rec.detail} (billing unknown: charged at worst case)"
        fields = (Jsonb(asdict(rec.usage)) if rec.usage else None, rec.latency_s, rec.stop_reason, rec.result,
                  detail)
        with self.conn.transaction():
            if self.pending is not None:
                self.conn.execute("UPDATE model_calls SET state = 'settled', cost_usd = %s, usage = %s, "
                                  "latency_s = %s, stop_reason = %s, result = %s, detail = %s, "
                                  "thinking_tokens = %s, billing_unknown = %s, settled_at = now() WHERE id = %s",
                                  (cost, *fields, rec.thinking_tokens, rec.billing_unknown, self.pending))
                self.pending = None
            else:   # never sent: refused by the guard, or token counting failed
                self._insert(rec, "settled", Decimal(0), fields)


# --- one job -------------------------------------------------------------------------------------------------------

def _exceptions(outcome: ExtractionOutcome) -> list[dict]:
    found = outcome.exceptions()
    if outcome.raw_extraction:
        found += [{"code": "DOCUMENT_INSTRUCTION", "text": i.text,
                   "evidence": [e.model_dump(mode="json") for e in i.evidence]}
                  for i in outcome.raw_extraction.instructions_in_document]
    return found


def process(conn: psycopg.Connection, store: ObjectStore, client, budget: Budget, c: Claim,
            hook: Hook | None = None) -> str:
    """Run one claimed job to an outcome. Returns the outcome status."""
    hook = hook or (lambda point: None)
    if c.claims > MAX_CLAIMS:
        _hold_without_result(conn, c, "WORKER_LOST", "technical_hold", "held")
        return "technical_hold"
    try:
        doc = _parsed_document(conn, store, c.case_id)
    except RejectedInput as exc:   # validated at intake, so this means the parser changed under a stored original
        log.error("case %s no longer parses: %s", c.case_id, exc.code)
        _hold_without_result(conn, c, f"PARSE_FAILED:{exc.code}", "needs_manual", "done", budget)
        return "needs_manual"

    pages = doc.metadata.get("pages", 1)
    cap = budget.case_cap(pages, 1)
    gate = SpendGate(conn, c, budget, cap, hook)
    outcome = extract(doc, client, budget, remaining_usd=cap - case_spent(conn, c.case_id),
                      authorize=gate.authorize, on_attempt=gate.record)
    conf = budget.doc["calls"]["extraction"]
    model, effort = (outcome.attempts[0].model, outcome.attempts[0].effort) if outcome.attempts else \
        (conf["model"], conf["effort"])
    job_state, case_status = OUTCOME[outcome.status]
    with conn.transaction():
        _fence(conn, c)
        result = conn.execute(
            "INSERT INTO extraction_results (case_id, job_id, fencing_token, status, hold_reason, model, effort, "
            "prompt_version, schema_version, parser_version, input_hash, budget_version, draft, raw_output, "
            "exceptions, values_checked) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "RETURNING id",
            (c.case_id, c.job_id, c.token, outcome.status, outcome.hold_reason, model, effort,
             PROMPT_VERSION, SCHEMA_VERSION, PARSER_VERSION, doc.input_hash, budget.doc["budget_version"],
             Jsonb(outcome.extraction.model_dump(mode="json")) if outcome.extraction else None,
             Jsonb(outcome.raw_extraction.model_dump(mode="json")) if outcome.raw_extraction else None,
             Jsonb(_exceptions(outcome)), outcome.values_checked)).fetchone()
        conn.execute("UPDATE jobs SET state = %s, hold_reason = %s, lease_until = NULL, updated_at = now() "
                     "WHERE id = %s", (job_state, outcome.hold_reason, c.job_id))
        transition(conn, c.case_id, case_status, actor=SERVICE_ACTOR, reason=outcome.hold_reason or outcome.status,
                   ref={"job_id": c.job_id, "extraction_result_id": result["id"]})
        if outcome.status == "draft":
            # Revision 1 (RC1-743): the draft resolved against reference data, committed with the result. PDF and
            # pasted intake carry no sender address, so customer identity rests on the document itself. The case row
            # is locked by the update above, as the identity protocol requires (RC1-745); a proven repeat closes the
            # case as linked_repeat here.
            artifacts = conn.execute("SELECT artifact_sha256 FROM case_artifacts WHERE case_id = %s "
                                     "ORDER BY position", (c.case_id,)).fetchall()
            create_first(conn, case_id=c.case_id, extraction_result_id=result["id"],
                         draft=outcome.extraction.model_dump(mode="json"),
                         extraction_versions={"schema": SCHEMA_VERSION, "prompt": PROMPT_VERSION,
                                              "parser": PARSER_VERSION},
                         date_cues=delivery_cues(doc), ship_cues=split_cues(doc),
                         source_set={"input_hash": doc.input_hash,
                                     "artifacts": [a["artifact_sha256"].strip() for a in artifacts]})
        if outcome.status in FINAL_OUTCOMES:   # the case's model spend is final: its cost per intake (ADR 0033)
            record_emission(conn, budget, c.case_id, outcome.status, pages,
                            len(outcome.extraction.lines) if outcome.extraction else 0)
        hook("before_finish_commit")
    log.info("case %s: %s (%s), $%s", c.case_id, outcome.status, outcome.hold_reason, outcome.cost_usd)
    return outcome.status


def work_one(settings: Settings, store: ObjectStore, client, budget: Budget, facts: FactsSource,
             hook: Hook | None = None, *, orders: ErpAdapter | None = None, notify: Notify | None = None) -> bool:
    """Claim and process one job: a submission first, then a conflict verification lookup, then an extraction, else
    a validation. Returns False when every queue is empty.

    `facts` is where validation reads prices and stock: the live ERP when deployed (RC1-759). There is no default,
    so nothing falls back to the never-fresh reference snapshot by accident.

    `notify` hands a case whose model spend became final to the cost sender (ADR 0033), after its outcome commits.

    `orders` is the destination adapter for submit jobs (RC1-748) and conflict verification lookups (RC1-777).
    Approved orders go first: each is one bounded call, and an approved intent should not wait behind model calls
    (PRD 16 warns at five minutes). Without it this process takes no submit or verification jobs and they stay
    queued, untouched; `main` refuses to start without it.
    """
    with connect(settings.database_url) as conn:
        conn.autocommit = True   # each step commits on its own; transactions are explicit
        if orders is not None:
            try:
                if submit_worker.work_one(conn, orders) is not None:
                    return True
            except StaleClaim:
                log.warning("submit job: claim lost to another worker before the attempt started")
                return True
            try:   # lookup-only verification of a submission conflict (RC1-777): never a POST
                if conflict_verify.work_one(conn, orders) is not None:
                    return True
            except StaleClaim:
                log.warning("verify job: claim lost to another worker before the lookup started")
                return True
        c = claim(conn)
        if c is None:
            return validation_jobs.work_one(conn, facts)
        try:
            status = process(conn, store, client, budget, c, hook)
        except StaleLease:
            log.warning("job %s: lease lost to another worker; result discarded", c.job_id)
            return True
    if notify is not None and status in FINAL_OUTCOMES:
        notify(c.case_id)
    return True


def next_due_seconds(database_url: str) -> float | None:
    """Seconds until queued work can next be claimed without a new signal; None when nothing is scheduled. Queued jobs
    are due now. A parked job whose time passed long ago waits on a dispatch resume, which is a write that rings."""
    with connect(database_url) as conn:
        due = conn.execute(
            "SELECT EXTRACT(EPOCH FROM min(due) - now())::float8 AS seconds FROM ("
            "  SELECT CASE WHEN state = 'queued' THEN now() "
            "              WHEN state = 'running' THEN lease_until "
            "              WHEN state = 'retry_scheduled' THEN not_before "
            "              WHEN state = 'held' AND hold_reason = %s AND NOT remote_wait_unresolved "
            "                   THEN GREATEST(not_before, remote_not_before) END AS due FROM jobs) d "
            "WHERE due > now() - make_interval(secs => %s)", (PARKED, DUE_GRACE_SECONDS)).fetchone()["seconds"]
    return None if due is None else max(0.0, due)


def _idle_wait(stop: threading.Event, bell: threading.Event, seconds: float) -> None:
    until = time.monotonic() + seconds
    while not bell.is_set() and (left := until - time.monotonic()) > 0:
        if stop.wait(min(left, BELL_SECONDS)):
            return


def run_until_stopped(stop: threading.Event, step: Callable[[], bool], *, once: bool = False,
                      poll_seconds: float = POLL_SECONDS, bell: threading.Event | None = None,
                      next_due: Callable[[], float | None] = lambda: None, active_seconds: float = ACTIVE_SECONDS,
                      idle_seconds: float = IDLE_SECONDS) -> int:
    """The worker loop: one bounded step at a time, stopping only between steps. A stop set during a step lets
    that step settle and prevents any further one, so a terminating worker claims no new work (RC1-863); an
    idle wait is interrupted the moment stop is set. Returns the number of steps taken.

    With a `bell`, a worker with nothing to do for `active_seconds` stops stepping until the bell rings, `next_due`
    passes, or `idle_seconds` pass (ADR 0052)."""
    steps = 0
    active_until = time.monotonic() + active_seconds
    while not stop.is_set():
        if bell is not None and bell.is_set():
            bell.clear()   # before the step: a ring during the step is kept for the next one
            active_until = time.monotonic() + active_seconds
        did = step()
        steps += 1
        if once:
            break
        if did:
            active_until = time.monotonic() + active_seconds
        elif bell is None or time.monotonic() < active_until:
            stop.wait(poll_seconds)
        else:
            due = next_due()
            _idle_wait(stop, bell, idle_seconds if due is None else min(idle_seconds, max(poll_seconds, due)))
    return steps


def submit_adapter(settings: Settings) -> ErpAdapter:
    """The destination for submit jobs. Refuses one that does not declare the guarantees ADR 0012 relies on
    (durable idempotency, authoritative lookup, atomic acceptance, structured no-create rejection)."""
    adapter = ErpAdapter(settings.erp_url, settings.erp_token, timeout=submit_worker.CREATE_TIMEOUT_SECONDS)
    try:
        adapter.require_capabilities()
    except CapabilityError as exc:
        raise SystemExit(f"worker refuses this destination: {exc}") from None
    return adapter


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true", help="process at most one job, then exit")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    diagnostics.install_excepthooks(log)
    settings = Settings.from_env()
    missing = [name for name, value in (("HARBOR_ERP_URL", settings.erp_url), ("HARBOR_ERP_TOKEN", settings.erp_token))
               if not value]
    if missing:   # fail closed: validation without live facts would never be approvable, or worse, be faked
        raise SystemExit(f"worker needs {', '.join(missing)}: validation reads live ERP prices and stock, "
                         "and approved orders are submitted to it")
    facts = ErpFacts(ErpAdapter(settings.erp_url, settings.erp_token, timeout=READ_TIMEOUT_SECONDS))
    orders = submit_adapter(settings)
    store, budget = ObjectStore(settings), load_budget()
    reference()   # load and integrity-check the reference data now, not inside the first outcome transaction
    # No SDK retries: every request sent is one the guard priced and the ledger records. A transient provider
    # failure becomes a technical hold that an operator resumes.
    client = anthropic.Anthropic(max_retries=0, timeout=CLIENT_TIMEOUT_S)
    # Cost per intake to Datadog, off the job path; without DD_API_KEY it records `disabled` and sends nothing.
    sender = Sender(settings.database_url, writer_from_env(), Config.from_env()).start()
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    bell = None
    if settings.worker_wake_port and not args.once:
        bell = threading.Event()
        wake.listen(settings.worker_wake_port, bell)
    run_until_stopped(stop, lambda: work_one(settings, store, client, budget, facts,
                                             orders=orders, notify=sender.notify), once=args.once,
                      bell=bell, next_due=lambda: next_due_seconds(settings.database_url))
    sender.stop()


if __name__ == "__main__":
    main()
