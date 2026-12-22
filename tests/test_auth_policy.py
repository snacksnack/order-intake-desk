"""Roles, capabilities, startup configuration and the cross-site rule (RC1-758). No services needed."""

import pytest
from starlette.requests import Request

from harbor.api.auth import LOOPBACK, AuthConfigError, check_config, cross_site_refusal
from harbor.api.policy import Capability, capabilities, roles_from_groups
from harbor.settings import DEFAULT_GROUPS, Settings

C = Capability


def okta(**over) -> Settings:
    base = dict(database_url="postgresql://unused", s3_bucket="b", s3_region="us-east-1", s3_endpoint_url=None,
                auth_mode="okta", public_origin="https://orders.example", oidc_issuer="https://tenant.okta.example",
                oidc_client_id="client", oidc_client_secret="secret", session_secret="s" * 32)
    return Settings(**{**base, **over})


@pytest.mark.parametrize("role, allowed", [
    ("viewer", {C.CASE_READ}),
    ("reviewer", {C.CASE_READ, C.INTAKE_CREATE, C.CASE_RESUME, C.CASE_REVALIDATE, C.CASE_CORRECT,
                  C.CASE_REJECT,     # RC1-764: reject an unsubmitted request (PRD section 4)
                  C.CASE_DECIDE}),   # RC1-761: decide an amendment, a PO collision or a repeat
    ("approver", {C.CASE_READ, C.CASE_APPROVE, C.CASE_REVALIDATE}),
    ("administrator", {C.CASE_READ, C.CASE_RESUME, C.SUBMISSION_RESUME, C.ADMIN_OPERATE}),
])
def test_role_capabilities(role, allowed):
    assert capabilities(frozenset({role})) == allowed


def test_one_identity_may_hold_reviewer_and_approver():
    assert {C.INTAKE_CREATE, C.CASE_APPROVE} <= capabilities(frozenset({"reviewer", "approver"}))


def test_only_a_reviewer_can_correct():
    # Approval is not permission to edit (RC1-746); an identity with both roles may do both (PRD section 4).
    assert C.CASE_CORRECT not in capabilities(frozenset({"approver"}))
    assert C.CASE_CORRECT in capabilities(frozenset({"reviewer", "approver"}))


def test_unknown_roles_grant_nothing():
    assert capabilities(frozenset({"root", "superuser"})) == frozenset()


@pytest.mark.parametrize("claim, roles", [
    (["harbor-reviewer", "Everyone"], {"reviewer"}),
    (["harbor-reviewer", "harbor-approver"], {"reviewer", "approver"}),
    (["Everyone", "harbor-reviewers"], set()),          # exact names only
    ("harbor-administrator", set()),                     # a string is not a list of groups
    (["harbor-administrator", 7], set()),                # neither is a mixed list
    (None, set()),
])
def test_groups_map_to_roles(claim, roles):
    assert roles_from_groups(claim, DEFAULT_GROUPS) == roles


def test_complete_okta_config_starts():
    check_config(okta())
    check_config(okta(public_origin="http://localhost:8000"))   # local live test against the real tenant


@pytest.mark.parametrize("over, message", [
    ({"oidc_client_secret": None}, "HARBOR_OIDC_CLIENT_SECRET"),
    ({"public_origin": None}, "HARBOR_PUBLIC_ORIGIN"),
    ({"session_secret": "short"}, "at least 32"),
    ({"oidc_issuer": "http://tenant.okta.example"}, "must be https"),
    ({"public_origin": "http://orders.example"}, "must be https"),
    ({"public_origin": "https://orders.example/app"}, "origin only"),
    ({"groups": {"viewer": "g", "reviewer": "g", "approver": "a", "administrator": "b"}}, "own Okta group"),
    ({"dev_roles": ("reviewer", "root")}, "unknown roles"),
])
def test_unsafe_okta_config_refuses_to_start(over, message):
    with pytest.raises(AuthConfigError, match=message):
        check_config(okta(**over))


def test_dev_local_is_refused_on_fly(monkeypatch):
    monkeypatch.setenv("FLY_APP_NAME", "order-intake-desk")
    with pytest.raises(AuthConfigError, match="refused on Fly"):
        check_config(okta(auth_mode="dev-local"))


def test_loopback_is_true_loopback_only():
    # dev-local is a developer-machine mode. In a cluster, in-Pod requests come from Pod IPs; adding those here
    # would turn every neighbor on the Pod network into the dev identity (RC1-866). Interactive cluster access is
    # the okta profile; CI seeds sessions externally (tests/session_fixtures.py). This set must not grow.
    assert LOOPBACK == {"127.0.0.1", "::1", "testclient"}


class _App:
    def __init__(self, settings):
        self.state = type("State", (), {"settings": settings})()


def _request(method: str, headers: dict[str, str], public_origin: str | None = "https://orders.example") -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    scope = {"type": "http", "method": method, "path": "/api/intakes/paste", "scheme": "https", "query_string": b"",
             "server": ("orders.example", 443), "headers": raw,
             "app": _App(okta(public_origin=public_origin))}
    return Request(scope)


@pytest.mark.parametrize("method, headers, refused", [
    ("GET", {}, False),                                                     # reads are not checked
    ("POST", {"Origin": "https://orders.example"}, False),
    ("POST", {"Origin": "https://evil.example"}, True),
    ("POST", {"Origin": "https://orders.example:8443"}, True),              # same host, other port
    ("POST", {"Origin": "https://app.orders.example"}, True),               # same site, other origin
    ("POST", {"Origin": "null"}, True),
    ("POST", {"Origin": "https://evil.example", "Sec-Fetch-Site": "same-origin"}, True),   # Origin wins
    ("POST", {"Sec-Fetch-Site": "same-origin"}, False),
    ("POST", {"Sec-Fetch-Site": "none"}, False),
    ("POST", {"Sec-Fetch-Site": "same-site"}, True),
    ("POST", {"Sec-Fetch-Site": "cross-site"}, True),
    ("POST", {}, True),                                                     # no evidence at all
    ("DELETE", {}, True),
])
def test_cross_site_matrix(method, headers, refused):
    assert (cross_site_refusal(_request(method, headers)) is not None) is refused


def test_without_public_origin_the_request_origin_is_expected():
    assert cross_site_refusal(_request("POST", {"Origin": "https://orders.example"}, public_origin=None)) is None
    assert cross_site_refusal(_request("POST", {"Origin": "https://evil.example"}, public_origin=None)) is not None
