"""The case audit timeline (RC1-750, ADR 0029; PRD AP-06) against real Postgres, S3 and the sandbox ERP.

What is proven here: every table the timeline reads refuses ordinary UPDATE, DELETE and TRUNCATE while its triggers
are enabled (the runtime role owns the tables and could disable them: RC1-778); a scripted case and focused scenarios
show every entry kind in the inventory with its actor, IDs, hashes and request ID where one was recorded; revalidation
requests are recorded only when accepted; snapshot paging has no gaps or duplicates across late commits, orders equal
timestamps deterministically, expires, and is bound to its case and scope.

Every test makes its own cases, so the module is xdist-safe.
"""

# ruff: noqa: F811  (pytest fixtures imported from other test modules are parameters here by design)

import dataclasses
import threading
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import psycopg
import pytest
from fastapi.testclient import TestClient

from harbor import timeline as tl
from harbor.api.app import create_app
from harbor.approval import approve as approve_now
from harbor.db import connect, migrate
from tests.integration.conftest import ADMIN_URL, SAME_ORIGIN
from tests.integration.test_approval import (  # noqa: F401
    approvable,
    approver_settings,
    body_from,
    case,
    client,
    confirmation,
    preview,
)
from tests.integration.test_corrections import validate_next
from tests.integration.test_link_decisions import pair, qty_instruction, sha
from tests.integration.test_link_decisions import post as decide
from tests.integration.test_reject import post_reject, technical_hold
from tests.integration.test_sandbox_erp import admin, http, sandbox  # noqa: F401
from tests.integration.test_submit_recovery import (  # noqa: F401
    EARLY,
    NOT_FOUND,
    REJECTION,
    Paused,
    Scripted,
    _exhausted,
    admin_client,
    due,
    fresh,
    go,
    resume,
)
from tests.integration.test_submit_worker import SandboxLive, approve, erp, expire_lease, fresh_dataset  # noqa: F401
from tests.integration.test_validation_jobs import validate_next as validate_snapshot
from tests.integration.test_worker import BUDGET, SNAPSHOT, empty_queue, paste, stub  # noqa: F401

# --- helpers ----------------------------------------------------------------------------------------------------------


def fetch(client, case_id, **params):
    r = client.get(f"/api/cases/{case_id}/timeline", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def entries(client, case_id, limit=500) -> list[dict]:
    """Every entry of a fresh snapshot, paged."""
    out, page = [], fetch(client, case_id, limit=limit)
    out += page["entries"]
    while page["next_cursor"]:
        page = fetch(client, case_id, cursor=page["next_cursor"])
        out += page["entries"]
    assert len(out) == page["snapshot"]["entries"]
    return out


def kinds(es) -> list[str]:
    return [e["kind"] for e in es]


def of(es, kind) -> list[dict]:
    return [e for e in es if e["kind"] == kind]


def in_order(es) -> bool:
    def key(e):
        k = e["id"].split(":", 1)[1]
        return tl.sort_key(datetime.fromisoformat(e["at"].replace("Z", "+00:00")), e["source"],
                           int(k) if k.isdigit() else k)
    return [key(e) for e in es] == sorted(key(e) for e in es)


SOURCES = {s.name: s for s in tl.SOURCES}


def assert_append_only(settings, es) -> None:
    """Each row behind an entry refuses UPDATE and DELETE from the runtime role. For submission_intents (status is
    mutable state) the columns the entry reads refuse change."""
    assert es
    with psycopg.connect(settings.database_url, autocommit=True) as conn:
        for e in es:
            src = SOURCES[e["source"]]
            key = e["id"].split(":", 1)[1]
            where = ("actor || ':' || client_request_id = %s" if src.table == "approval_requests"
                     else f"{src.key}::text = %s")
            change = ("created_at = created_at + interval '1 second'" if src.table == "submission_intents"
                      else f"{src.key.split(',')[0]} = DEFAULT")   # reaches the trigger, unlike id = id
            for sql in (f"UPDATE {src.table} SET {change} WHERE {where}", f"DELETE FROM {src.table} WHERE {where}"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(sql, (key,))
            assert conn.execute(f"SELECT count(*) FROM {src.table} WHERE {where}", (key,)).fetchone()[0] == 1


def viewer(settings, store) -> TestClient:
    return TestClient(create_app(dataclasses.replace(settings, dev_roles=("viewer",)), store), headers=SAME_ORIGIN)


def revalidate(client, case_id, revision):
    return client.post(f"/api/cases/{case_id}/revalidate", json={"revision": revision})


def requests_of(settings, case_id) -> list[dict]:
    with connect(settings.database_url) as conn:
        return conn.execute("SELECT * FROM revalidation_requests WHERE case_id = %s ORDER BY id", (case_id,)).fetchall()


# --- the guards: catalog and an isolated database ---------------------------------------------------------------------

ROW_GUARDS = ("refuse_change", "submission_intents_guard")


def test_every_table_the_timeline_reads_has_enabled_update_delete_and_truncate_guards(settings):
    with psycopg.connect(settings.database_url) as conn:
        rows = conn.execute(
            "SELECT c.relname, p.proname, t.tgtype, t.tgenabled FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
            "JOIN pg_proc p ON p.oid = t.tgfoid WHERE NOT t.tgisinternal AND c.relname = ANY(%s)",
            (list(tl.READ_TABLES),)).fetchall()
    for table in tl.READ_TABLES:
        mine = [r for r in rows if r[0] == table and r[3] == "O"]
        # tgtype bits: 1 row, 2 before, 8 delete, 16 update, 32 truncate
        assert any(p in ROW_GUARDS and t & 1 and t & 2 and t & 8 and t & 16 for _, p, t, _ in mine), table
        assert any(p == "refuse_truncate" and t & 2 and t & 32 for _, p, t, _ in mine), table
    assert {s.table for s in tl.SOURCES} <= set(tl.READ_TABLES)


@pytest.fixture(scope="module")
def isolated():
    """A database of its own: if a TRUNCATE guard failed, nothing another test relies on is lost."""
    name = f"harbor_trunc_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    url = ADMIN_URL.rsplit("/", 1)[0] + f"/{name}"
    migrate(url)
    with psycopg.connect(url) as conn:
        case_id = uuid.uuid4()
        conn.execute("INSERT INTO cases (id, channel, submitted_by, scope) VALUES (%s, 'paste', 'dev:local', 'harbor')",
                     (case_id,))
        conn.execute("INSERT INTO case_events (case_id, from_status, to_status, actor) VALUES "
                     "(%s, 'received', 'received', 'test')", (case_id,))
    yield url
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


@pytest.mark.parametrize("table", tl.READ_TABLES)
def test_truncate_is_refused_on_each_table(isolated, table):
    """CASCADE, because a plain TRUNCATE of a referenced table stops at the foreign-key check before any trigger."""
    for statement in (f"TRUNCATE {table} CASCADE", f"TRUNCATE ONLY {table} CASCADE"):
        with psycopg.connect(isolated) as conn, \
                pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only: TRUNCATE refused"):
            conn.execute(statement)


@pytest.mark.parametrize("statement", ["TRUNCATE cases CASCADE", "TRUNCATE jobs, cases CASCADE",
                                       "TRUNCATE case_events CASCADE", "TRUNCATE submission_intents CASCADE"])
def test_truncate_cascade_is_refused_on_the_tables_it_reaches(isolated, statement):
    with psycopg.connect(isolated) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege,
                                                         match="append-only: TRUNCATE refused"):
        conn.execute(statement)
    with psycopg.connect(isolated) as conn:
        assert conn.execute("SELECT count(*) FROM case_events").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM cases").fetchone()[0] == 1


def test_the_owner_can_still_bypass_the_guards(isolated):
    """Documented, not endorsed: the runtime role owns the tables, so disabling a trigger lifts the guard. AP-06 is
    not complete until RC1-778 separates the runtime role from the owner."""
    with psycopg.connect(isolated) as conn:
        conn.execute("ALTER TABLE case_events DISABLE TRIGGER case_events_no_truncate")
        conn.execute("TRUNCATE case_events")
        assert conn.execute("SELECT count(*) FROM case_events").fetchone()[0] == 0
        conn.rollback()
        assert conn.execute("SELECT count(*) FROM case_events").fetchone()[0] == 1


# --- revalidation requests --------------------------------------------------------------------------------------------


def test_an_accepted_revalidation_is_recorded_and_a_pending_one_says_so_without_a_new_job(client, settings, store,
                                                                                         case):
    validate_snapshot(settings)
    first = revalidate(client, case, 1)
    again = revalidate(client, case, 1)
    assert first.status_code == again.status_code == 202
    assert first.json()["validation_job"]["queued"] and not again.json()["validation_job"]["queued"]
    rows = requests_of(settings, case)
    assert [r["outcome"] for r in rows] == ["queued", "already_pending"]
    assert rows[0]["job_id"] == rows[1]["job_id"] == first.json()["validation_job"]["job_id"]
    assert [r["request_id"] for r in rows] == [first.headers["X-Request-Id"], again.headers["X-Request-Id"]]
    assert {r["actor"] for r in rows} == {"dev:local"}
    with connect(settings.database_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM jobs WHERE case_id = %s AND kind = 'validate' "
                            "AND state = 'queued'", (case,)).fetchone()["n"] == 1
    es = of(entries(client, case), "validation.requested")
    assert [e["detail"]["outcome"] for e in es] == ["queued", "already_pending"]
    assert [e["request_id"] for e in es] == [r["request_id"] for r in rows]


def test_a_refused_revalidation_records_nothing(client, settings, store, case):
    validate_snapshot(settings)
    assert revalidate(client, case, 2).status_code == 409                       # stale revision
    assert revalidate(viewer(settings, store), case, 1).status_code == 403     # no capability
    assert revalidate(client, str(uuid.uuid4()), 1).status_code == 404          # no such case
    assert requests_of(settings, case) == []


def test_revalidation_requests_are_append_only(client, settings, case):
    validate_snapshot(settings)
    assert revalidate(client, case, 1).status_code == 202
    assert_append_only(settings, of(entries(client, case), "validation.requested"))


# --- the scripted case -----------------------------------------------------------------------------------------------


def test_a_scripted_case_shows_every_step_in_order_with_actors_ids_and_hashes(client, settings, store, sandbox, erp,
                                                                             http, case):
    live = SandboxLive(erp)
    link = client.post(f"/api/cases/{case}/originals/{sha(client, case)}/link")
    assert link.status_code == 200
    approvable(client, settings, case, live)                         # validate, correct twice, validate each
    assert revalidate(client, case, 3).status_code == 202
    validate_next(settings, live)
    r = client.post(f"/api/cases/{case}/approve", json=body_from(preview(client, case)))
    assert r.status_code == 201
    intent = r.json()["intent"]
    admin(http, "/admin/faults", kind="temporary_429", external_ref=intent["external_ref"],
          params={"retry_after": 7}, times=1)
    assert go(settings, erp, env=EARLY).action == "retry_scheduled"
    due(settings, case)
    assert go(settings, erp).action == "submitted"

    es = entries(client, case, limit=7)                              # paged in sevens
    assert in_order(es) and len({e["id"] for e in es}) == len(es)
    seen = Counter(kinds(es))
    for k, n in {"intake.delivered": 1, "processing.extracted": 1, "revision.resolved_draft": 1,
                 "revision.selection": 1, "revision.correction": 1, "validation.reported": 4, "validation.requested": 1,
                 "approval.recorded": 1, "submission.intent_created": 1, "submission.dispatch_authorized": 2,
                 "submission.dispatch_outcome": 2, "original.link_issued": 1}.items():
        assert seen[k] == n, k
    assert seen["exception.resolved"] >= 1 and seen["exception.opened"] >= 1
    states = [(e["detail"]["from"], e["detail"]["to"]) for e in of(es, "case.status_changed")]
    assert states == [("received", "extracting"), ("extracting", "draft_ready"), ("draft_ready", "approved"),
                      ("approved", "submitting"), ("submitting", "submitted")]

    # The order follows the steps.
    first = {k: kinds(es).index(k) for k in seen}
    assert first["intake.delivered"] < first["processing.extracted"] < first["revision.resolved_draft"] \
        < first["revision.selection"] < first["revision.correction"] < first["validation.requested"] \
        < first["approval.recorded"] < first["submission.dispatch_authorized"]

    # Actors where the row records one; none invented where it does not.
    assert of(es, "intake.delivered")[0]["actor"] == "dev:local"
    assert {e["actor"] for e in of(es, "revision.selection") + of(es, "revision.correction")} == {"dev:local"}
    assert of(es, "revision.resolved_draft")[0]["actor"] == "service:worker"
    assert of(es, "approval.recorded")[0]["actor"] == "dev:local"
    assert {e["actor"] for e in of(es, "submission.dispatch_authorized")} == {None}
    assert of(es, "case.status_changed")[-1]["actor"] == "service:submit"

    # IDs and hashes tie the steps together.
    approval = of(es, "approval.recorded")[0]
    reports = of(es, "validation.reported")
    assert approval["refs"]["revision"] == 3 and approval["refs"]["report_id"] == reports[-1]["refs"]["report_id"]
    assert approval["hashes"]["report_sha256"] == reports[-1]["hashes"]["report_sha256"]
    assert approval["hashes"]["revision_sha256"] == of(es, "revision.correction")[-1]["hashes"]["payload_sha256"]
    created = of(es, "submission.intent_created")[0]
    assert created["refs"]["intent_id"] == intent["id"]
    assert created["hashes"]["command_sha256"] == approval["hashes"]["command_sha256"]
    for a in of(es, "submission.dispatch_authorized"):
        assert a["hashes"]["body_sha256"] == approval["hashes"]["command_sha256"]
    outcomes = of(es, "submission.dispatch_outcome")
    assert [o["detail"]["classification"] for o in outcomes] == ["THROTTLED", "CREATED"]
    assert outcomes[0]["detail"]["retry_after"] == 7 and outcomes[1]["detail"]["verified"]
    assert outcomes[1]["refs"]["order_id"] == of(es, "case.status_changed")[-1]["refs"]["order_id"]
    assert of(es, "processing.extracted")[0]["hashes"]["input_hash"]

    # Request IDs only where recorded.
    assert of(es, "original.link_issued")[0]["request_id"] == link.headers["X-Request-Id"]
    assert approval["request_id"] == r.headers["X-Request-Id"]
    for k in ("intake.delivered", "validation.requested"):
        assert of(es, k)[0]["request_id"]
    for k in ("revision.correction", "case.status_changed", "validation.reported", "submission.dispatch_authorized"):
        assert {e["request_id"] for e in of(es, k)} == {None}, k

    # No source content: no draft, report, response or filename fields, anywhere.
    flat = repr(es)
    for word in ("payload\": {", "'response'", "response_raw", "filename", "idempotency_key", "'evidence'"):
        assert word not in flat
    assert_append_only(settings, es)


# --- focused scenarios ----------------------------------------------------------------------------------------------


def test_a_technical_hold_and_its_resume(client, settings, store):
    case_id = technical_hold(client, settings, store)
    assert client.post(f"/api/cases/{case_id}/resume").status_code == 202
    es = entries(client, case_id)
    [held] = of(es, "processing.extracted")
    assert (held["detail"]["status"], held["reason"]) == ("technical_hold", "PROVIDER_ERROR")
    resumed = [e for e in of(es, "case.status_changed") if e["detail"] == {"from": "technical_hold", "to": "received"}]
    assert [(e["actor"], e["reason"]) for e in resumed] == [("dev:local", "technical hold resumed")]
    assert_append_only(settings, es)


def test_a_submission_hold_lookups_and_an_administrators_resume(client, admin_client, settings, sandbox, erp, http,
                                                                case):
    intent = _exhausted(settings, sandbox, erp, http, case, client)
    r = resume(admin_client, intent, reason="ERP outage over; continue")
    assert r.status_code == 201
    assert go(settings, erp).action == "submitted"
    es = entries(admin_client, case)
    [res] = of(es, "submission.resumed")
    assert (res["actor"], res["reason"], res["request_id"]) == ("dev:local", "ERP outage over; continue", None)
    assert res["refs"]["resume_id"] == r.json()["resume"]["id"]
    assert of(es, "reconcile.lookup_authorized") and of(es, "reconcile.lookup_outcome")
    assert {o["detail"]["classification"] for o in of(es, "submission.dispatch_outcome")} >= {"UNKNOWN", "CREATED"}
    holds = [e for e in of(es, "case.status_changed") if e["detail"]["to"] == "submission_hold"]
    assert holds and holds[0]["actor"] == "service:submit" and holds[0]["reason"]
    assert_append_only(settings, es)


def test_a_rejection_reopening_and_a_late_conflict(client, settings, sandbox, erp, case):
    approve(client, settings, case, erp)
    a = Paused(settings, fresh(sandbox), "sent")
    expire_lease(settings, case)
    assert go(settings, Scripted(sandbox, sends=[REJECTION], lookups=[NOT_FOUND])).action == "rejected"
    assert a.release().action == "stale"
    es = entries(client, case)
    [inv] = of(es, "approval.invalidated")
    assert inv["detail"] == {"reasons": ["INSUFFICIENT_STOCK"], "reopen": "reopened"}
    [reo] = of(es, "case.reopened")
    assert reo["refs"]["rejected_attempt_id"] == inv["refs"]["rejected_attempt_id"]
    [conflict] = of(es, "reconcile.conflict_recorded")
    assert conflict["detail"]["codes"] == ["CREATED_AND_REJECTED"] and conflict["actor"]
    assert conflict["refs"]["trigger"].startswith("outcome:")
    assert {o["detail"]["classification"] for o in of(es, "submission.dispatch_outcome")} == {"REJECTED", "CREATED"}
    assert kinds(es).index("approval.invalidated") < kinds(es).index("reconcile.conflict_recorded")
    assert_append_only(settings, es)


def test_a_reviewers_rejection(client, settings, case):
    r = post_reject(client, case, 1)
    assert r.status_code == 201, r.text
    es = entries(client, case)
    [rej] = of(es, "case.rejected")
    assert (rej["actor"], rej["request_id"], rej["detail"]["from"]) == ("dev:local", r.headers["X-Request-Id"],
                                                                        "draft_ready")
    assert rej["reason"] == "Customer withdrew the request by phone"
    assert of(es, "case.status_changed")[-1]["refs"]["rejection_id"] == rej["refs"]["rejection_id"]
    assert_append_only(settings, es)


def test_links_and_decisions_appear_on_both_cases(client, settings, store):
    a, b = pair(client, settings, store)
    r = decide(client, settings, b, "apply_amendment", corrections=[qty_instruction(client, b)])
    assert r.status_code == 201, r.text
    inherited = client.post(f"/api/cases/{a}/originals/{sha(client, b)}/link")
    assert inherited.status_code == 200
    ea, eb = entries(client, a), entries(client, b)
    for es, role in ((ea, "logical"), (eb, "secondary")):
        assert of(es, "link.recorded")[-1]["detail"]["role"] == role
        [d] = of(es, "link.decided")
        assert (d["detail"], d["actor"], d["request_id"]) == ({"decision": "apply_amendment", "role": role},
                                                              "dev:local", r.headers["X-Request-Id"])
    [amend] = of(ea, "revision.amendment")
    assert amend["refs"]["link_decision_id"] == of(ea, "link.decided")[0]["refs"]["decision_id"]
    [opened] = of(ea, "original.link_issued")
    assert opened["detail"]["via"] == "inherited" and opened["refs"]["source_case_id"] == b
    assert_append_only(settings, ea + eb)


def test_a_second_approver_reconfirming_an_approval(client, settings, case):
    approvable(client, settings, case)
    body = body_from(preview(client, case))
    assert client.post(f"/api/cases/{case}/approve", json=body).status_code == 201
    mine = {**body, "client_request_id": f"second-{uuid.uuid4()}"}
    code, _ = approve_now(settings.database_url, case, scope="harbor", actor="okta:second-approver",
                          confirmation=confirmation(mine), request_id="req-second")
    assert code == 200
    es = entries(client, case)
    assert len(of(es, "approval.recorded")) == 1
    [again] = of(es, "approval.confirmed_existing")
    assert (again["actor"], again["request_id"]) == ("okta:second-approver", "req-second")
    assert again["refs"]["approval_id"] == of(es, "approval.recorded")[0]["refs"]["approval_id"]
    assert_append_only(settings, es)


# --- paging -----------------------------------------------------------------------------------------------------------


def test_pages_join_to_the_whole_snapshot_and_a_cursor_repeats_its_page(client, settings, case):
    validate_snapshot(settings)
    whole = fetch(client, case, limit=500)["entries"]
    paged = entries(client, case, limit=2)
    assert [e["id"] for e in paged] == [e["id"] for e in whole]
    first = fetch(client, case, limit=2)
    cursor = first["next_cursor"]
    assert fetch(client, case, cursor=cursor) == fetch(client, case, cursor=cursor)
    assert first["order"] == tl.ORDER and "not causal or commit order" in first["order"]


def test_late_commits_and_appends_never_shift_a_snapshot(client, settings, case):
    """A transaction stamps its row, then an ordinary request commits a later one, then the first page is read
    (it includes that later row), then the first transaction commits. Its row sorts before the cursor: paging by
    timestamp alone would skip it. The snapshot leaves it out of this paging; a new snapshot shows it in place."""
    validate_snapshot(settings)
    with connect(settings.database_url) as conn:
        ids = conn.execute("SELECT r.id AS revision_id, j.id AS job_id FROM revisions r JOIN jobs j "
                           "ON j.revision_id = r.id WHERE r.case_id = %s", (case,)).fetchone()
    late = psycopg.connect(settings.database_url)
    try:
        late.execute("INSERT INTO revalidation_requests (case_id, revision_id, job_id, outcome, actor) "
                     "VALUES (%s, %s, %s, 'already_pending', 'dev:local')", (case, ids["revision_id"], ids["job_id"]))
        assert revalidate(client, case, 1).status_code == 202            # committed, stamped after the late row
        validate_snapshot(settings)                                       # more entries after it
        probe = entries(client, case)
        cut = kinds(probe).index("validation.requested") + 1
        first = fetch(client, case, limit=cut)                            # the first page ends at that row
        assert first["entries"][-1]["kind"] == "validation.requested" and first["next_cursor"]
        total = first["snapshot"]["entries"]
        late.commit()
        assert revalidate(client, case, 1).status_code == 202            # and an ordinary append during paging
        seen, page = list(first["entries"]), first
        while page["next_cursor"]:
            page = fetch(client, case, cursor=page["next_cursor"])
            seen += page["entries"]
    finally:
        late.close()
    assert [e["id"] for e in seen] == [e["id"] for e in probe]           # exactly the snapshot: no gap, no duplicate
    assert len(seen) == total
    after = entries(client, case)
    reqs = of(after, "validation.requested")
    assert [r["detail"]["outcome"] for r in reqs] == ["already_pending", "queued", "queued"]
    late_row = reqs[0]
    assert after.index(late_row) < after.index(first["entries"][-1])     # before the cursor in timestamp order
    assert late_row["id"] not in {e["id"] for e in seen}


def test_equal_timestamps_order_by_source_then_row_key(client, settings, case):
    validate_snapshot(settings)
    with connect(settings.database_url) as conn:
        row = conn.execute("SELECT r.id AS rev, j.id AS job FROM revisions r JOIN jobs j ON j.revision_id = r.id "
                           "WHERE r.case_id = %s", (case,)).fetchone()
        rev, job = row["rev"], row["job"]
        at = datetime(2030, 1, 1, tzinfo=UTC)
        for _ in range(11):
            conn.execute("INSERT INTO revalidation_requests (case_id, revision_id, job_id, outcome, actor, created_at) "
                         "VALUES (%s, %s, %s, 'queued', 'dev:local', %s)", (case, rev, job, at))
        conn.execute("INSERT INTO artifact_access (case_id, scope, actor, artifact_sha256, via, source_case_id, "
                     "position, signed_at, expires_at, created_at) SELECT %s, 'harbor', 'dev:local', artifact_sha256, "
                     "'own', case_id, position, %s, %s + interval '120 seconds', %s FROM case_artifacts "
                     "WHERE case_id = %s", (case, at, at, at, case))
    es = [e for e in entries(client, case, limit=4) if e["at"] == "2030-01-01T00:00:00Z"]
    assert [e["source"] for e in es] == ["artifact_access"] + ["revalidation_request"] * 11
    keys = [int(e["id"].split(":")[1]) for e in es[1:]]
    assert keys == sorted(keys)                                           # numerically: 9 before 10
    assert tl.sort_key(at, "x", 9) < tl.sort_key(at, "x", 10)
    assert [e["id"] for e in entries(client, case, limit=3)] == [e["id"] for e in entries(client, case, limit=500)]


def test_an_expired_or_evicted_snapshot_answers_410(client, settings, case, monkeypatch):
    first = fetch(client, case, limit=1)
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("UPDATE timeline_snapshots SET captured_at = now() - interval '1 hour', "
                     "expires_at = now() - interval '1 minute' WHERE case_id = %s", (case,))
    r = client.get(f"/api/cases/{case}/timeline", params={"cursor": first["next_cursor"]})
    assert (r.status_code, r.json()["error"]["code"]) == (410, "CURSOR_EXPIRED")
    fetch(client, case)                                                   # a new capture deletes expired copies
    with psycopg.connect(settings.database_url) as conn:
        assert conn.execute("SELECT count(*) FROM timeline_snapshots WHERE expires_at <= now()").fetchone()[0] == 0
    r = client.get(f"/api/cases/{case}/timeline", params={"cursor": first["next_cursor"]})
    assert (r.status_code, r.json()["error"]["code"]) == (410, "CURSOR_EXPIRED")
    # An actor keeps a bounded number: the oldest is evicted, and its cursor answers 410 too.
    monkeypatch.setattr(tl, "MAX_LIVE_SNAPSHOTS", 2)
    old = fetch(client, case, limit=1)["next_cursor"]
    fetch(client, case, limit=1)
    fetch(client, case, limit=1)
    r = client.get(f"/api/cases/{case}/timeline", params={"cursor": old})
    assert (r.status_code, r.json()["error"]["code"]) == (410, "CURSOR_EXPIRED")


def test_scope_role_and_cursor_binding(client, settings, store, case):
    other = paste(client)
    cursor = fetch(client, case, limit=1)["next_cursor"]
    assert fetch(viewer(settings, store), case, cursor=cursor)["entries"]          # case.read is enough
    r = client.get(f"/api/cases/{other}/timeline", params={"cursor": cursor})
    assert (r.status_code, r.json()["error"]["code"]) == (400, "INVALID_CURSOR")
    for bad in ("garbage", "eyJ2IjoxfQ", tl._encode(str(uuid.uuid4()), -1, 2)):
        r = client.get(f"/api/cases/{case}/timeline", params={"cursor": bad})
        assert (r.status_code, r.json()["error"]["code"]) == (400, "INVALID_CURSOR")
    for params in ({"limit": 0}, {"limit": 501}, {"cursor": cursor, "limit": 5}):
        r = client.get(f"/api/cases/{case}/timeline", params=params)
        assert (r.status_code, r.json()["error"]["code"]) == (400, "INVALID_LIMIT")
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("UPDATE cases SET scope = 'another-distributor' WHERE id = %s", (case,))
    try:
        for params in ({}, {"cursor": cursor}):
            r = client.get(f"/api/cases/{case}/timeline", params=params)
            assert (r.status_code, r.json()["error"]["code"]) == (404, "NOT_FOUND")
        assert client.get(f"/api/cases/{uuid.uuid4()}/timeline").status_code == 404
    finally:
        with psycopg.connect(settings.database_url) as conn:
            conn.execute("UPDATE cases SET scope = 'harbor' WHERE id = %s", (case,))
    assert fetch(client, case)["entries"]


# --- races (review of 93b40eb) ----------------------------------------------------------------------------------------


def test_concurrent_captures_by_one_actor_never_exceed_the_cap(settings, case, monkeypatch):
    """Eight captures read at once (held together inside collect), then publish. The actor's advisory lock
    serializes eviction and publication, so at most the cap is live afterwards. Each request gets its page or a 410
    for a copy a later capture evicted, never an empty success."""
    monkeypatch.setattr(tl, "MAX_LIVE_SNAPSHOTS", 2)
    original, barrier = tl.collect, threading.Barrier(8)

    def together(*args):
        barrier.wait(timeout=30)
        return original(*args)

    monkeypatch.setattr(tl, "collect", together)
    actor = f"okta:race-{uuid.uuid4().hex[:8]}"

    def one(_):
        try:
            return tl.page(settings.database_url, case, scope="harbor", actor=actor, limit=2)
        except tl.TimelineRefused as err:
            return err

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(one, range(8)))
    with connect(settings.database_url) as conn:
        live = conn.execute("SELECT count(*) AS n FROM timeline_snapshots WHERE captured_by = %s",
                            (actor,)).fetchone()["n"]
    assert live == 2
    for r in results:
        if isinstance(r, tl.TimelineRefused):
            assert (r.status, r.code) == (410, "CURSOR_EXPIRED")
        else:
            assert len(r["entries"]) == 2 and r["next_cursor"]
    assert any(not isinstance(r, tl.TimelineRefused) for r in results)


def _delete_before_read(settings, sid_of):
    def hook(point):
        if point == "before_read":
            with psycopg.connect(settings.database_url) as other:
                other.execute("DELETE FROM timeline_snapshots WHERE id = %s", (sid_of(),))
    return hook


def test_a_copy_deleted_before_a_page_read_answers_410_not_an_empty_page(settings, case):
    first = tl.page(settings.database_url, case, scope="harbor", actor="dev:local", limit=1)
    sid, _, _ = tl._decode(first["next_cursor"])
    with pytest.raises(tl.TimelineRefused) as err:
        tl.page(settings.database_url, case, scope="harbor", actor="dev:local", cursor=first["next_cursor"],
                hook=_delete_before_read(settings, lambda: sid))
    assert (err.value.status, err.value.code) == (410, "CURSOR_EXPIRED")


def test_the_first_page_is_read_from_its_published_copy_and_410s_if_it_is_gone(settings, case):
    def latest():
        with connect(settings.database_url) as conn:
            return conn.execute("SELECT id FROM timeline_snapshots WHERE case_id = %s ORDER BY captured_at DESC "
                                "LIMIT 1", (case,)).fetchone()["id"]
    with pytest.raises(tl.TimelineRefused) as err:
        tl.page(settings.database_url, case, scope="harbor", actor="dev:local", limit=1,
                hook=_delete_before_read(settings, latest))
    assert (err.value.status, err.value.code) == (410, "CURSOR_EXPIRED")
