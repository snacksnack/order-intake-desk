"""Okta sign-in and server-side enforcement (RC1-758), end to end through Authlib against a mock identity provider.

MockOkta speaks the org authorization server's shapes (discovery, token, keys) over httpx2.MockTransport and signs real
RS256 ID tokens, so the app's own code path runs unchanged: authorize redirect with PKCE, code exchange, JWKS fetch,
ID-token validation, group-to-role mapping, session issue. This is a mock, not the live tenant; the live check is in
the README and the PR.
"""

import base64
import hashlib
import json
import time
import uuid
from urllib.parse import parse_qs, quote, urlsplit

import httpx
import httpx2
import psycopg
import pytest
from fastapi.testclient import TestClient
from joserfc import jwt
from joserfc.jwk import OctKey, RSAKey

from harbor.api.app import create_app
from harbor.settings import Settings
from tests.integration.conftest import count

ISSUER = "https://harbor-test.okta.example"
ORIGIN = "http://localhost:8000"
CLIENT_ID = "0oa-harbor-test"
CLIENT_SECRET = "client-secret-for-tests-only"
PASTE = "PO 4471\nShip to: Harbor Law LLP\n2 x HO-PEN-BLU-12 at 8.40"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class MockOkta:
    def __init__(self, origin: str = ORIGIN):
        self.origin = origin
        self.key = RSAKey.generate_key(2048, parameters={"kid": "k1", "use": "sig", "alg": "RS256"})
        self.other_key = RSAKey.generate_key(2048, parameters={"kid": "k1"})   # same kid, wrong key
        self.codes: dict[str, dict] = {}
        self.advertised_issuer = ISSUER   # what discovery claims; a hostile or misrouted document may differ
        self.token_requests: list[dict] = []

    def authorize(self, location: str, user: dict, tamper: str | None = None) -> str:
        """What Okta does between the redirect and the callback: check the request, issue a one-time code."""
        url = urlsplit(location)
        assert f"{url.scheme}://{url.netloc}{url.path}" == f"{ISSUER}/v1/authorize"
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        assert q["response_type"] == "code" and q["client_id"] == CLIENT_ID
        assert q["redirect_uri"] == f"{self.origin}/auth/callback"
        assert q["code_challenge_method"] == "S256" and q["state"] and q["nonce"]
        assert set(q["scope"].split()) == {"openid", "profile", "email", "groups"}
        code = uuid.uuid4().hex
        self.codes[code] = {"user": user, "nonce": q["nonce"], "challenge": q["code_challenge"], "tamper": tamper}
        return f"/auth/callback?code={code}&state={q['state']}"

    def id_token(self, user: dict, nonce: str, tamper: str | None) -> str:
        now = int(time.time())
        claims = {"iss": ISSUER, "aud": CLIENT_ID, "sub": user["sub"], "iat": now, "exp": now + 3600,
                  "nonce": nonce, "email": user.get("email"), "name": user.get("name")}
        if "groups" in user:
            claims["groups"] = user["groups"]
        header, key = {"alg": "RS256", "kid": "k1"}, self.key
        match tamper:
            case "issuer":
                claims["iss"] = "https://attacker.okta.example"
            case "audience":
                claims["aud"] = "0oa-some-other-app"
            case "expired":
                claims.update(iat=now - 7200, exp=now - 3600)
            case "nonce":
                claims["nonce"] = "not-the-nonce-we-sent"
            case "no-sub":
                del claims["sub"]
            case "signature":
                key = self.other_key
            case "hs256":
                header, key = {"alg": "HS256", "kid": "k1"}, OctKey.import_key(CLIENT_SECRET.encode())
            case "none":
                return f"{_b64(json.dumps({'alg': 'none'}).encode())}.{_b64(json.dumps(claims).encode())}."
        return jwt.encode(header, claims, key)

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path == "/.well-known/openid-configuration":
            return httpx2.Response(200, json={
                "issuer": self.advertised_issuer, "authorization_endpoint": f"{ISSUER}/v1/authorize",
                "token_endpoint": f"{ISSUER}/v1/token", "jwks_uri": f"{ISSUER}/v1/keys",
                "id_token_signing_alg_values_supported": ["RS256"]})
        if path == "/v1/keys":
            return httpx2.Response(200, json={"keys": [self.key.as_dict(private=False)]})
        if path == "/v1/token":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.token_requests.append(form)
            grant = self.codes.pop(form.get("code"), None)        # one-time codes
            if grant is None:
                return httpx2.Response(400, json={"error": "invalid_grant"})
            verifier = form.get("code_verifier", "")
            if _b64(hashlib.sha256(verifier.encode()).digest()) != grant["challenge"]:
                return httpx2.Response(400, json={"error": "invalid_grant", "error_description": "PKCE failed"})
            if request.headers.get("authorization") != "Basic " + base64.b64encode(
                    f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode():
                return httpx2.Response(401, json={"error": "invalid_client"})
            if grant["tamper"] == "no-id-token":
                return httpx2.Response(200, json={"access_token": "at", "token_type": "Bearer", "expires_in": 3600})
            return httpx2.Response(200, json={
                "access_token": "at", "token_type": "Bearer", "expires_in": 3600, "scope": "openid",
                "id_token": self.id_token(grant["user"], grant["nonce"], grant["tamper"])})
        return httpx2.Response(404)


@pytest.fixture
def idp():
    return MockOkta()


@pytest.fixture
def okta_settings(settings):
    return Settings(**{**settings.__dict__, "auth_mode": "okta", "public_origin": ORIGIN, "oidc_issuer": ISSUER,
                       "oidc_client_id": CLIENT_ID, "oidc_client_secret": CLIENT_SECRET,
                       "session_secret": "t" * 40})


@pytest.fixture
def app(okta_settings, store, idp):
    return create_app(okta_settings, store, idp_transport=httpx2.MockTransport(idp.handler))


def browser(app, origin: str = ORIGIN) -> TestClient:
    return TestClient(app, base_url=origin, headers={"Origin": origin}, follow_redirects=False)


def user(*groups: str, sub: str | None = None) -> dict:
    return {"sub": sub or f"00u{uuid.uuid4().hex[:12]}", "email": "dana@harbor.example", "name": "Dana Reyes",
            "groups": list(groups)}


def sign_in(client: TestClient, idp: MockOkta, who: dict, tamper: str | None = None,
            login: str = "/auth/login") -> httpx.Response:
    start = client.get(login)
    assert start.status_code == 302
    return client.get(idp.authorize(start.headers["location"], who, tamper))


def signed_in(app, idp, *groups) -> TestClient:
    c = browser(app)
    r = sign_in(c, idp, user(*groups))
    assert r.status_code == 303 and r.headers["location"] == "/"
    return c


CASE = "/cases/0b6f2d4e-3c1a-4f7e-9a2b-5d8c7e6f1a20"


@pytest.mark.parametrize("given, lands", [
    (None, "/"), ("/", "/"), (CASE, CASE),
    # Refused, all landing on the screen's home: external, protocol-relative, backslash, encoded and double-encoded
    # slashes, scheme tricks, other local paths, a query or fragment, upper-case or malformed ids.
    ("https://evil.example/", "/"), ("//evil.example/cases", "/"), ("/\\evil.example", "/"),
    ("%2F%2Fevil.example", "/"), ("%252F%252Fevil.example", "/"), ("/%2e%2e/api/me", "/"),
    ("javascript:alert(1)", "/"), ("/api/me", "/"), ("/auth/logout", "/"), (CASE + "?x=1", "/"),
    (CASE + "#x", "/"), (CASE.upper(), "/"), ("/cases/not-a-uuid", "/"), (CASE + "/", "/"),
    ("/cases/0b6f2d4e-3c1a-4f7e-9a2b-5d8c7e6f1a20%0d%0aSet-Cookie:x=1", "/"),
])
def test_sign_in_returns_only_to_a_supported_local_route(app, idp, given, lands):
    """RC1-760: `next` is kept with the sign-in transaction (the signed /auth cookie) and must name one of the
    screen's routes exactly; anything else is dropped and sign-in lands on the screen's home."""
    c = browser(app)
    login = "/auth/login" if given is None else f"/auth/login?next={quote(given, safe='')}"
    r = sign_in(c, idp, user("harbor-reviewer"), login=login)
    assert r.status_code == 303 and r.headers["location"] == lands


def test_next_is_not_carried_in_the_identity_provider_round_trip(app, idp):
    c = browser(app)
    start = c.get(f"/auth/login?next={quote(CASE, safe='')}")
    assert CASE not in start.headers["location"] and "cases" not in start.headers["location"]


def test_sign_in_creates_a_server_side_session(app, idp, okta_settings):
    c = browser(app)
    who = user("harbor-reviewer", "harbor-approver", "Everyone")
    r = sign_in(c, idp, who)
    assert r.status_code == 303
    cookie = r.headers["set-cookie"]
    assert "harbor_session=" in cookie and "HttpOnly" in cookie and "SameSite=lax" in cookie and "Path=/" in cookie
    me = c.get("/api/me").json()
    assert me["actor"] == f"okta:{who['sub']}" and me["via"] == "okta" and me["scope"] == "harbor"
    assert me["roles"] == ["approver", "reviewer"]
    assert "case.approve" in me["capabilities"] and "intake.create" in me["capabilities"]
    # PKCE and client authentication were both used at the token endpoint.
    assert idp.token_requests[-1]["code_verifier"] and idp.token_requests[-1]["grant_type"] == "authorization_code"
    # The database holds a hash of the cookie, never the cookie itself.
    token = c.cookies["harbor_session"]
    with psycopg.connect(okta_settings.database_url) as conn:
        rows = conn.execute("SELECT token_sha256, subject, roles FROM sessions WHERE subject = %s",
                            (who["sub"],)).fetchall()
    assert rows == [(hashlib.sha256(token.encode()).hexdigest(), who["sub"], ["approver", "reviewer"])]


def test_cookies_are_secure_on_an_https_origin(okta_settings, store):
    origin = "https://orders.harbor.example"
    idp = MockOkta(origin)
    app = create_app(Settings(**{**okta_settings.__dict__, "public_origin": origin}), store,
                     idp_transport=httpx2.MockTransport(idp.handler))
    c = browser(app, origin)
    start = c.get("/auth/login")
    txn = start.headers["set-cookie"].lower()
    assert "harbor_signin=" in txn and "secure" in txn and "path=/auth" in txn and "httponly" in txn
    r = c.get(idp.authorize(start.headers["location"], user("harbor-viewer")))
    assert r.status_code == 303 and "Secure" in r.headers["set-cookie"]


@pytest.mark.parametrize("tamper", ["issuer", "audience", "expired", "nonce", "no-sub", "signature", "hs256", "none",
                                    "no-id-token"])
def test_an_unverifiable_id_token_creates_no_session(app, idp, okta_settings, tamper, caplog):
    before = count(okta_settings, "sessions")
    c = browser(app)
    with caplog.at_level("WARNING", logger="harbor.auth"):
        r = sign_in(c, idp, user("harbor-administrator"), tamper)
    assert r.status_code == 401 and r.json()["error"]["code"] == "SIGN_IN_FAILED"
    # The operator can see why; the browser cannot.
    assert any(m.startswith("sign-in failed") for m in caplog.messages), caplog.messages
    assert "harbor_session" not in c.cookies
    assert count(okta_settings, "sessions") == before
    assert c.get("/api/me").status_code == 401


@pytest.mark.parametrize("groups", [(), ("Everyone",), ("harbor-reviewers",)])
def test_no_harbor_group_means_no_session(app, idp, okta_settings, groups):
    before = count(okta_settings, "sessions")
    r = sign_in(browser(app), idp, user(*groups))
    assert r.status_code == 403 and "not in a Harbor group" in r.json()["error"]["message"]
    assert count(okta_settings, "sessions") == before


def test_the_issuer_is_pinned_to_configuration_not_to_discovery(app, idp):
    # Discovery and the token agree on another issuer: Authlib alone would accept that pairing.
    idp.advertised_issuer = "https://attacker.okta.example"
    r = sign_in(browser(app), idp, user("harbor-administrator"), "issuer")
    assert r.status_code == 401


def test_groups_claim_missing_entirely_means_no_session(app, idp, caplog):
    who = user()
    del who["groups"]
    with caplog.at_level("WARNING", logger="harbor.auth"):
        assert sign_in(browser(app), idp, who).status_code == 403
    assert any("groups claim absent" in m for m in caplog.messages), caplog.messages


def test_forged_state_and_replayed_codes_are_refused(app, idp):
    c = browser(app)
    start = c.get("/auth/login")
    callback = idp.authorize(start.headers["location"], user("harbor-reviewer"))
    forged = callback.rsplit("state=", 1)[0] + "state=attacker-chosen"
    assert c.get(forged).status_code == 401
    # The forged attempt cleared the sign-in transaction, so the genuine callback cannot complete it either.
    assert c.get(callback).status_code == 401
    # A code from another browser's sign-in cannot be completed here (no transaction for its state).
    other = browser(app)
    stolen = idp.authorize(other.get("/auth/login").headers["location"], user("harbor-reviewer"))
    assert browser(app).get(stolen).status_code == 401


def test_a_code_is_good_once(app, idp):
    c = browser(app)
    start = c.get("/auth/login")
    callback = idp.authorize(start.headers["location"], user("harbor-reviewer"))
    assert c.get(callback).status_code == 303
    assert c.get(callback).status_code == 401


def test_unreachable_identity_provider_fails_closed(okta_settings, store):
    def down(request):
        raise httpx2.ConnectError("no route to host")
    c = browser(create_app(okta_settings, store, idp_transport=httpx2.MockTransport(down)))
    r = c.get("/auth/login")
    assert r.status_code == 503 and r.json()["error"]["code"] == "SIGN_IN_FAILED"


def _paste(c: TestClient) -> httpx.Response:
    # New text each time: identical bytes again would be a repeat delivery (200), not a new case (RC1-745).
    return c.post("/api/intakes/paste", json={"text": f"{PASTE}Ref {uuid.uuid4()}\n"},
                  headers={"Idempotency-Key": uuid.uuid4().hex})


def test_each_role_gets_exactly_its_capabilities(app, idp, okta_settings):
    reviewer = signed_in(app, idp, "harbor-reviewer")
    created = _paste(reviewer)
    assert created.status_code == 201
    case_id = created.json()["case"]["case_id"]
    allowed = {   # role -> (can paste, can resume)
        "harbor-viewer": (False, False), "harbor-reviewer": (True, True),
        "harbor-approver": (False, False), "harbor-administrator": (False, True)}
    for group, (can_paste, can_resume) in allowed.items():
        c = signed_in(app, idp, group)
        assert c.get(f"/api/cases/{case_id}").status_code == 200, group   # every role reads
        cases, jobs = count(okta_settings, "cases"), count(okta_settings, "jobs")
        r = _paste(c)
        assert r.status_code == (201 if can_paste else 403), group
        if not can_paste:
            assert r.json()["error"]["code"] == "FORBIDDEN"
            assert (count(okta_settings, "cases"), count(okta_settings, "jobs")) == (cases, jobs)   # no side effect
        r = c.post(f"/api/cases/{case_id}/resume")
        # A queued case is not resumable (409); what matters here is whether the role got past the check.
        assert r.status_code == (409 if can_resume else 403), group


def test_signed_out_callers_get_401_and_no_side_effects(app, okta_settings):
    c = browser(app)
    before = count(okta_settings, "cases")
    for r in (_paste(c), c.get(f"/api/cases/{uuid.uuid4()}"), c.post(f"/api/cases/{uuid.uuid4()}/resume"),
              c.get("/api/me")):
        assert r.status_code == 401 and r.json()["error"]["code"] == "UNAUTHENTICATED"
    assert count(okta_settings, "cases") == before


def test_loopback_is_not_an_identity_in_okta_mode(app):
    assert TestClient(app).get("/api/me").status_code == 401   # the test transport's client is "testclient"


def test_sign_out_ends_the_session_on_the_server(app, idp):
    c = signed_in(app, idp, "harbor-reviewer")
    token = c.cookies["harbor_session"]
    assert c.post("/auth/logout").status_code == 204
    assert c.get("/api/me").status_code == 401
    replay = browser(app)
    replay.cookies.set("harbor_session", token)                       # a copied cookie is dead too
    assert replay.get("/api/me").status_code == 401


def test_expired_and_forged_sessions_are_refused(app, idp, okta_settings):
    c = signed_in(app, idp, "harbor-reviewer")
    token = c.cookies["harbor_session"]
    with psycopg.connect(okta_settings.database_url) as conn:
        conn.execute("UPDATE sessions SET created_at = now() - interval '9 hours', expires_at = now() - interval "
                     "'1 hour' WHERE token_sha256 = %s", (hashlib.sha256(token.encode()).hexdigest(),))
    assert c.get("/api/me").status_code == 401
    forged = browser(app)
    forged.cookies.set("harbor_session", "guessed-token")
    assert forged.get("/api/me").status_code == 401


def test_cross_site_writes_are_refused_before_any_work(app, idp, okta_settings):
    c = signed_in(app, idp, "harbor-reviewer")
    before = count(okta_settings, "cases")
    for headers in ({"Origin": "https://evil.example"}, {"Origin": "null"}):
        r = c.post("/api/intakes/paste", json={"text": PASTE},
                   headers={**headers, "Idempotency-Key": uuid.uuid4().hex})
        assert r.status_code == 403 and r.json()["error"]["code"] == "CROSS_SITE"
    bare = TestClient(app, base_url=ORIGIN)                            # no Origin, no Sec-Fetch-Site
    bare.cookies.set("harbor_session", c.cookies["harbor_session"])
    r = bare.post("/api/intakes/paste", json={"text": PASTE}, headers={"Idempotency-Key": uuid.uuid4().hex})
    assert r.status_code == 403 and r.json()["error"]["code"] == "CROSS_SITE"
    assert count(okta_settings, "cases") == before


def test_a_case_outside_the_callers_scope_looks_absent(app, idp, okta_settings):
    reviewer = signed_in(app, idp, "harbor-reviewer")
    case_id = _paste(reviewer).json()["case"]["case_id"]
    with psycopg.connect(okta_settings.database_url) as conn:
        conn.execute("UPDATE cases SET scope = 'another-distributor' WHERE id = %s", (case_id,))
    try:
        for r in (reviewer.get(f"/api/cases/{case_id}"), reviewer.post(f"/api/cases/{case_id}/resume")):
            assert r.status_code == 404 and r.json()["error"]["code"] == "NOT_FOUND"
    finally:
        with psycopg.connect(okta_settings.database_url) as conn:
            conn.execute("UPDATE cases SET scope = 'harbor' WHERE id = %s", (case_id,))


def test_dev_local_has_no_sign_in_routes(client):
    assert client.get("/auth/login").status_code == 404
