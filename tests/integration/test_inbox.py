"""The review inbox (RC1-818, ADR 0047; PRD 6.1) against real Postgres: one scoped, keyset-paged read whose blocker
count is the case screen's own. Cases are made the way production makes them (a paste, then the worker with a stubbed
extraction), and the tests share one database, so every listing is narrowed by a PO unique to the test."""
# ruff: noqa: F811  (pytest fixtures imported from other test modules are parameters here by design)

import dataclasses
import uuid

import psycopg
from fastapi.testclient import TestClient

from harbor import inbox
from harbor.api.app import create_app
from tests.integration.conftest import SAME_ORIGIN, seed_status
from tests.integration.test_identity import make, view
from tests.integration.test_worker import empty_queue, paste  # noqa: F401  (autouse fixture)


def token() -> str:
    return uuid.uuid4().hex[:8].upper()


def listing(client, **params) -> dict:
    r = client.get("/api/cases", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_a_row_carries_what_the_screen_shows_and_the_same_blocker_count(client, settings, store):
    tok = token()
    first = make(client, settings, store, f"WM-{tok}-1")
    later = make(client, settings, store, f"WM-{tok}-1", qty="3", amount="$162.00")   # same PO: a linked delivery
    rows = {r["case_id"]: r for r in listing(client, q=tok)["cases"]}
    assert set(rows) == {first, later}
    for case_id, row in rows.items():
        screen = view(client, case_id)
        assert row["status"] == screen["status"] and row["received_at"] == screen["received_at"]
        assert row["revision"] == screen["revision"]["number"]
        assert row["blockers"] == len(screen["blockers"]), case_id
        assert row["po"] == screen["identity"]["po_original"] == f"WM-{tok}-1"
        assert row["customer"] == {"id": screen["identity"]["customer_id"], "name": "Whitlock & Marsh LLP"}
        assert row["last_activity_at"] >= row["received_at"]
        assert row["dataset"]["status"] in ("open", "unbound", "pending")
    assert rows[later]["blockers"] >= 1   # the later delivery of the same PO cannot create a second order


def test_a_case_not_yet_extracted_has_no_customer_po_or_revision(client, settings):
    tok = token()
    case_id = paste(client, f"Purchase order {tok}\n2 cartons of copy paper\n")   # no worker run
    row = next(r for r in listing(client, q=case_id[:13])["cases"] if r["case_id"] == case_id)
    assert row["status"] == "received" and row["customer"] is None and row["po"] is None
    assert row["revision"] is None and row["blockers"] == 0


def test_search_by_case_id_prefix_or_po_and_filter_by_state(client, settings, store):
    tok = token()
    a = make(client, settings, store, f"WM-{tok}-A")
    b = make(client, settings, store, f"WM-{tok}-B")
    assert [r["case_id"] for r in listing(client, q=a[:8])["cases"]] == [a]
    assert [r["case_id"] for r in listing(client, q=f"{tok}-b")["cases"]] == [b]   # PO search ignores case
    assert listing(client, q=f"{tok}%")["cases"] == []   # % and _ are matched literally, not as wildcards
    assert listing(client, q=f"{tok}_A")["cases"] == []
    seed_status(settings, b, "needs_manual")
    assert [r["case_id"] for r in listing(client, q=tok, state="needs_manual")["cases"]] == [b]
    assert [r["case_id"] for r in listing(client, q=tok, state="draft_ready")["cases"]] == [a]


def test_pages_are_keyset_ordered_by_age_without_gaps_or_repeats(client, settings, store):
    tok = token()
    made = [make(client, settings, store, f"WM-{tok}-{i}") for i in range(3)]
    page1 = listing(client, q=tok, limit=2)
    assert [r["case_id"] for r in page1["cases"]] == made[:2] and page1["next_cursor"]
    page2 = listing(client, q=tok, limit=2, cursor=page1["next_cursor"])
    assert [r["case_id"] for r in page2["cases"]] == made[2:] and page2["next_cursor"] is None
    newest = listing(client, q=tok, sort="newest", limit=2)
    rest = listing(client, q=tok, sort="newest", limit=2, cursor=newest["next_cursor"])
    assert [r["case_id"] for r in newest["cases"] + rest["cases"]] == made[::-1]


def test_cases_of_a_retired_epoch_are_listed_only_on_request(client, settings, store, monkeypatch):
    tok = token()
    case_id = make(client, settings, store, f"WM-{tok}-R")
    epoch = listing(client, q=tok)["current_epoch"]
    # A case's epoch never changes (the schema refuses it), so move the inbox's idea of the current epoch instead:
    # as after a reset, this case now belongs to an earlier epoch.
    monkeypatch.setattr(inbox, "current_epoch", lambda conn: epoch + 1)
    assert listing(client, q=tok)["cases"] == []
    [row] = listing(client, q=tok, include_retired="true")["cases"]
    assert row["case_id"] == case_id and row["dataset"]["epoch"] == epoch


def test_a_case_in_another_scope_is_not_listed(client, settings, store):
    tok = token()
    case_id = make(client, settings, store, f"WM-{tok}-S")
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("UPDATE cases SET scope = 'another-distributor' WHERE id = %s", (case_id,))
    try:
        assert listing(client, q=tok)["cases"] == []
        assert listing(client, q=case_id)["cases"] == []
    finally:
        with psycopg.connect(settings.database_url) as conn:
            conn.execute("UPDATE cases SET scope = 'harbor' WHERE id = %s", (case_id,))


def test_bad_parameters_are_refused_and_reading_needs_sign_in(client, settings):
    for params, code in [({"state": "lost"}, "INVALID_STATE"), ({"sort": "age"}, "INVALID_SORT"),
                         ({"limit": 0}, "INVALID_LIMIT"), ({"limit": 101}, "INVALID_LIMIT"),
                         ({"cursor": "not-a-cursor"}, "INVALID_CURSOR"), ({"q": "x" * 101}, "INVALID_QUERY")]:
        r = client.get("/api/cases", params=params)
        assert r.status_code == 400 and r.json()["error"]["code"] == code, (params, r.text)
    viewer = TestClient(create_app(dataclasses.replace(settings, dev_roles=("viewer",))), headers=SAME_ORIGIN)
    assert viewer.get("/api/cases", params={"limit": 1}).status_code == 200
    nobody = TestClient(create_app(dataclasses.replace(settings, auth_mode="")), headers=SAME_ORIGIN)
    assert nobody.get("/api/cases").status_code == 401
