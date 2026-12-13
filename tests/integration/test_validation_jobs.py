"""Validation reports (RC1-744, PRD 9, AP-01) against real Postgres: each revision queues its validation in the same
transaction, reports are immutable and linked to the revision they checked, a refresh appends a new report, and a
fenced-out worker writes nothing."""

from datetime import timedelta

import psycopg
import pytest

from harbor.db import connect
from harbor.reference import load_reference
from harbor.revisions import select
from harbor.validation import SnapshotFacts
from harbor.validation_jobs import StaleClaim, build_report, claim, process, store_report
from harbor.worker import work_one
from tests.integration.test_revisions import drafted, pick  # noqa: F401  (fixture)
from tests.integration.test_worker import BUDGET, SNAPSHOT, empty_queue, stub  # noqa: F401  (autouse fixture)

REF = load_reference("v1")
FACTS = SnapshotFacts(REF)


def pinned():
    """The clock at the snapshot's own as_of: the only time snapshot facts are fresh."""
    return REF.inventory.as_of


def jobs(settings, case_id):
    with connect(settings.database_url) as conn:
        return conn.execute("SELECT j.kind, j.state, r.number FROM jobs j LEFT JOIN revisions r "
                            "ON r.id = j.revision_id WHERE j.case_id = %s ORDER BY j.id", (case_id,)).fetchall()


def reports(settings, case_id):
    with connect(settings.database_url) as conn:
        return conn.execute("SELECT v.*, r.number FROM validation_reports v JOIN revisions r ON r.id = v.revision_id "
                            "WHERE v.case_id = %s ORDER BY v.id", (case_id,)).fetchall()


def validate_next(settings, clock=pinned):
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        c = claim(conn)
        assert c is not None
        return process(conn, c, FACTS, clock)


def test_revision_one_queues_its_validation(settings, drafted):  # noqa: F811
    assert [(j["kind"], j["state"], j["number"]) for j in jobs(settings, drafted)] == \
        [("extract", "done", None), ("validate", "queued", 1)]


def test_the_worker_validates_with_snapshot_facts_which_are_stale(client, settings, drafted):  # noqa: F811
    assert work_one(settings, None, stub(), BUDGET, SNAPSHOT)   # no extraction queued: it takes the validate job
    (report,) = reports(settings, drafted)
    assert report["number"] == 1 and report["ruleset_version"] == "validate-1.5"
    assert report["facts"]["source"] == "snapshot" and not report["approvable"]
    codes = {e["code"] for e in report["report"]["exceptions"]}
    assert "VALIDATION_STALE" in codes   # the real clock is long past the snapshot
    assert "AMBIGUOUS_PRODUCT" in codes  # "2 cases blue pens"
    case = client.get(f"/api/cases/{drafted}").json()["case"]
    assert case["validation"]["report_id"] == report["id"] and case["validation"]["revision"] == 1
    assert case["validation"]["approvable"] is False


def test_exceptions_are_rows_of_their_report(settings, drafted):  # noqa: F811
    report_id = validate_next(settings)
    with connect(settings.database_url) as conn:
        rows = conn.execute("SELECT code, line, severity, outcome, exception_key, scope FROM validation_exceptions "
                            "WHERE report_id = %s ORDER BY id", (report_id,)).fetchall()
        body = conn.execute("SELECT report FROM validation_reports WHERE id = %s", (report_id,)).fetchone()["report"]
    assert [(r["code"], r["line"]) for r in rows] == [(e["code"], e["line"]) for e in body["exceptions"]]
    assert ("AMBIGUOUS_PRODUCT", 1) in [(r["code"], r["line"]) for r in rows]
    assert all(r["outcome"] in ("fail", "unknown") for r in rows)


def test_reports_and_exceptions_are_append_only(settings, drafted):  # noqa: F811
    report_id = validate_next(settings)
    with psycopg.connect(settings.database_url) as conn:
        for sql in ("UPDATE validation_reports SET approvable = true WHERE id = %s",
                    "DELETE FROM validation_reports WHERE id = %s",
                    "UPDATE validation_exceptions SET code = 'X' WHERE report_id = %s"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
                conn.execute(sql, (report_id,))


def test_a_selection_queues_validation_of_the_new_revision_only(client, settings, drafted):  # noqa: F811
    first = validate_next(settings)
    select(settings.database_url, drafted, expected_revision=1, actor="okta|reviewer", selection=pick())
    assert [(j["kind"], j["number"]) for j in jobs(settings, drafted)][-1] == ("validate", 2)
    second = validate_next(settings)
    by_id = {r["id"]: r for r in reports(settings, drafted)}
    assert by_id[first]["number"] == 1 and by_id[second]["number"] == 2   # the old report stays on revision 1
    case = client.get(f"/api/cases/{drafted}").json()["case"]
    assert case["validation"]["revision"] == 2
    lines = case["validation"]["order"]["lines"]
    assert (lines[0]["sku"], lines[0]["base_qty"]) == ("PEN-2001", 288)   # 2 cases x 144 pens, now resolved


def test_a_refresh_appends_a_report_and_never_rewrites_the_draft(settings, drafted):  # noqa: F811
    validate_next(settings)
    with connect(settings.database_url) as conn:
        rev = conn.execute("SELECT id, payload_sha256 FROM revisions WHERE case_id = %s", (drafted,)).fetchone()
        stale = build_report(conn, rev["id"], FACTS, lambda: pinned() + timedelta(seconds=301))
        with conn.transaction():
            store_report(conn, drafted, rev["id"], stale, "okta|reviewer")
        again = conn.execute("SELECT payload_sha256 FROM revisions WHERE id = %s", (rev["id"],)).fetchone()
    assert again["payload_sha256"] == rev["payload_sha256"]
    first, refreshed = reports(settings, drafted)
    assert first["revision_id"] == refreshed["revision_id"]
    assert "VALIDATION_STALE" not in {e["code"] for e in first["report"]["exceptions"]}
    assert "VALIDATION_STALE" in {e["code"] for e in refreshed["report"]["exceptions"]}


def test_a_report_cannot_point_at_another_cases_revision(settings, drafted):  # noqa: F811
    with connect(settings.database_url) as conn:
        rev = conn.execute("SELECT id FROM revisions WHERE case_id = %s", (drafted,)).fetchone()
        report = build_report(conn, rev["id"], FACTS, pinned)
        other = conn.execute("SELECT id FROM cases WHERE id <> %s LIMIT 1", (drafted,)).fetchone()
        if other is None:
            pytest.skip("needs a second case in the session database")
        with pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
            store_report(conn, str(other["id"]), rev["id"], report, "test")


def test_a_fenced_out_worker_writes_no_report(settings, drafted):  # noqa: F811
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        c = claim(conn)
        conn.execute("UPDATE jobs SET fencing_token = fencing_token + 1 WHERE id = %s", (c.job_id,))  # taken over
        with pytest.raises(StaleClaim):
            process(conn, c, FACTS, pinned)
    assert reports(settings, drafted) == []
