"""The CI session-fixture harness (RC1-866) against an okta-mode app whose identity provider is unreachable:
every grant and refusal below goes through the normal cookie and Origin authorization, never an IdP call. A seeded
cookie is indistinguishable from a signed-in one to the app; refusal of expired, ended, out-of-scope, anonymous
and wrong-origin requests proves the harness tests the real policy, not a side door."""

import uuid

import httpx as httpx2
import psycopg
import pytest

from harbor.api.app import create_app
from harbor.api.auth import SESSION_COOKIE
from harbor.settings import Settings
from tests.integration.test_auth import CLIENT_ID, CLIENT_SECRET, ISSUER, ORIGIN, PASTE, browser
from tests.session_fixtures import seed_session


def _no_idp(request):
    raise AssertionError(f"the identity provider must never be contacted: {request.url}")


@pytest.fixture()
def okta_settings(settings):
    return Settings(**{**settings.__dict__, "auth_mode": "okta", "public_origin": ORIGIN, "oidc_issuer": ISSUER,
                       "oidc_client_id": CLIENT_ID, "oidc_client_secret": CLIENT_SECRET,
                       "session_secret": "t" * 40})


@pytest.fixture()
def app(okta_settings, store):
    return create_app(okta_settings, store, idp_transport=httpx2.MockTransport(_no_idp))


def _client(app, token: str | None, origin: str = ORIGIN):
    c = browser(app, origin)
    if token is not None:
        c.cookies.set(SESSION_COOKIE, token)
    return c


def _paste(c) -> httpx2.Response:
    return c.post("/api/intakes/paste", json={"text": f"{PASTE}Ref {uuid.uuid4()}\n"},
                  headers={"Idempotency-Key": uuid.uuid4().hex})


def test_a_seeded_session_authorizes_like_a_real_one(app, okta_settings):
    token = seed_session(okta_settings.database_url, ["reviewer", "approver"], subject="ci-reviewer-1")
    c = _client(app, token)
    me = c.get("/api/me")
    assert me.status_code == 200
    body = me.json()
    assert body["actor"] == "okta:ci-reviewer-1" and body["via"] == "okta"
    assert body["roles"] == ["approver", "reviewer"]
    assert _paste(c).status_code == 201


def test_a_seeded_viewer_reads_but_cannot_write(app, okta_settings):
    c = _client(app, seed_session(okta_settings.database_url, ["viewer"]))
    assert c.get("/api/me").status_code == 200
    assert _paste(c).status_code == 403


def test_an_expired_seeded_session_is_refused(app, okta_settings):
    token = seed_session(okta_settings.database_url, ["reviewer"], subject="ci-expired")
    with psycopg.connect(okta_settings.database_url) as conn:
        # The table's check forbids inserting an expired row, so age a valid one into the past.
        conn.execute("UPDATE sessions SET created_at = now() - interval '1 hour', "
                     "expires_at = now() - interval '30 minutes' WHERE subject = 'ci-expired'")
    assert _client(app, token).get("/api/me").status_code == 401


def test_an_ended_seeded_session_is_refused(app, okta_settings):
    token = seed_session(okta_settings.database_url, ["reviewer"], subject="ci-ended")
    with psycopg.connect(okta_settings.database_url) as conn:
        conn.execute("UPDATE sessions SET ended_at = now() WHERE subject = 'ci-ended'")
    assert _client(app, token).get("/api/me").status_code == 401


def test_a_session_seeded_in_another_scope_is_refused(app, okta_settings):
    c = _client(app, seed_session(okta_settings.database_url, ["reviewer"], scope="someone-else"))
    assert c.get("/api/me").status_code == 401


def test_anonymous_requests_are_refused(app):
    c = _client(app, None)
    assert c.get("/api/me").status_code == 401
    assert _paste(c).status_code == 401


def test_a_wrong_origin_write_is_refused_even_with_a_valid_session(app, okta_settings):
    token = seed_session(okta_settings.database_url, ["reviewer"])
    refused = _paste(_client(app, token, origin="https://evil.example"))
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "CROSS_SITE"
    assert _paste(_client(app, token)).status_code == 201, "the same session succeeds from the right origin"


def test_unknown_roles_are_refused_at_the_seed(okta_settings):
    with pytest.raises(ValueError, match="unknown roles"):
        seed_session(okta_settings.database_url, ["admin"])
