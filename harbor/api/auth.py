"""Who is calling and what they may do. Fails closed.

Modes (HARBOR_AUTH_MODE):
- "okta": a signed-in Okta session (harbor.api.oidc) is the only identity. Configuration is checked at startup.
- "dev-local": requests from the machine itself act as one local user holding HARBOR_DEV_ROLES. Refused on Fly.
- anything else, including unset: every API call answers 401.

Every endpoint names the capability it needs (harbor.api.policy). FastAPI resolves the dependency before the handler
runs, so a refused call never reaches a write.
"""

import hashlib
import os
from dataclasses import dataclass
from urllib.parse import urlsplit

import psycopg
from fastapi import HTTPException, Request

from harbor.api.policy import Capability, capabilities
from harbor.settings import ROLES, Settings

LOOPBACK = {"127.0.0.1", "::1", "testclient"}   # "testclient" is the in-process ASGI test transport
DEV_ACTOR = "dev:local"
SESSION_COOKIE = "harbor_session"
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


class AuthConfigError(RuntimeError):
    """The deployment's auth configuration is incomplete or unsafe; the app refuses to start."""


@dataclass(frozen=True)
class Principal:
    actor: str                     # stable audit identity: "okta:<sub>" or "dev:local"
    roles: frozenset[str]
    capabilities: frozenset[Capability]
    scope: str
    via: str                       # "okta" or "dev-local"
    email: str | None = None
    name: str | None = None

    def public(self) -> dict:
        return {"actor": self.actor, "name": self.name, "email": self.email, "via": self.via, "scope": self.scope,
                "roles": sorted(self.roles), "capabilities": sorted(self.capabilities)}


def check_config(settings: Settings) -> None:
    """Refuse to start with a configuration that would authenticate the wrong people. Called by create_app."""
    unknown = set(settings.dev_roles) - set(ROLES)
    if unknown:
        raise AuthConfigError(f"HARBOR_DEV_ROLES names unknown roles: {sorted(unknown)}")
    if settings.auth_mode == "dev-local" and os.environ.get("FLY_APP_NAME"):
        raise AuthConfigError("dev-local auth is for a developer machine; it is refused on Fly")
    if settings.auth_mode != "okta":
        return
    missing = [name for name, value in (
        ("HARBOR_OIDC_ISSUER", settings.oidc_issuer), ("HARBOR_OIDC_CLIENT_ID", settings.oidc_client_id),
        ("HARBOR_OIDC_CLIENT_SECRET", settings.oidc_client_secret), ("HARBOR_PUBLIC_ORIGIN", settings.public_origin),
        ("HARBOR_SESSION_SECRET", settings.session_secret)) if not value]
    if missing:
        raise AuthConfigError(f"okta auth needs {', '.join(missing)}")
    if len(settings.session_secret) < 32:
        raise AuthConfigError("HARBOR_SESSION_SECRET must be at least 32 characters")
    for name, url in (("HARBOR_OIDC_ISSUER", settings.oidc_issuer), ("HARBOR_PUBLIC_ORIGIN", settings.public_origin)):
        parts = urlsplit(url)
        local = parts.hostname in ("localhost", "127.0.0.1")
        if parts.scheme != "https" and not (name == "HARBOR_PUBLIC_ORIGIN" and local):
            raise AuthConfigError(f"{name} must be https (http is allowed only for a localhost public origin)")
    origin = urlsplit(settings.public_origin)
    if origin.path or origin.query or origin.fragment:
        raise AuthConfigError("HARBOR_PUBLIC_ORIGIN is an origin only: scheme://host[:port]")
    if len(set(settings.groups.values())) != len(settings.groups):
        raise AuthConfigError("each role needs its own Okta group")


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _session_principal(settings: Settings, token: str) -> Principal | None:
    with psycopg.connect(settings.database_url) as conn:
        row = conn.execute(
            "SELECT subject, roles, scope, email, name FROM sessions WHERE token_sha256 = %s AND ended_at IS NULL "
            "AND expires_at > now() AND scope = %s", (token_hash(token), settings.scope)).fetchone()
    if row is None:
        return None
    roles = frozenset(r for r in row[1] if r in ROLES)
    return Principal(actor=f"okta:{row[0]}", roles=roles, capabilities=capabilities(roles), scope=row[2],
                     via="okta", email=row[3], name=row[4])


def _unauthenticated() -> HTTPException:
    return HTTPException(status_code=401, detail={"code": "UNAUTHENTICATED", "message": "Sign-in required."})


def principal(request: Request) -> Principal:
    settings: Settings = request.app.state.settings
    if settings.auth_mode == "okta":
        token = request.cookies.get(SESSION_COOKIE)
        found = _session_principal(settings, token) if token else None
        if found is None:
            raise _unauthenticated()
        return found
    host = request.client.host if request.client else None
    if settings.auth_mode == "dev-local" and host in LOOPBACK:
        roles = frozenset(settings.dev_roles)
        return Principal(actor=DEV_ACTOR, roles=roles, capabilities=capabilities(roles), scope=settings.scope,
                         via="dev-local")
    raise _unauthenticated()


def require(capability: Capability):
    """Dependency: the caller is signed in and holds `capability`, else 401/403 before the handler runs."""
    def dependency(request: Request) -> Principal:
        who = principal(request)
        if capability not in who.capabilities:
            raise HTTPException(status_code=403, detail={"code": "FORBIDDEN",
                                                         "message": f"Your role does not allow {capability.value}."})
        return who
    return dependency


def expected_origin(request: Request) -> str:
    settings: Settings = request.app.state.settings
    if settings.public_origin:
        return settings.public_origin
    return f"{request.url.scheme}://{request.url.netloc}"


def cross_site_refusal(request: Request) -> str | None:
    """Why an unsafe request must be refused as possibly cross-site, or None to let it through.

    Session cookies are SameSite=Lax, and this check sits on top (the Program Copilot rule, strictest evidence first):
    an Origin header must match exactly; without one, Sec-Fetch-Site must say same-origin or none; with neither header
    the request is refused. dev-local gets the same check, because any page in the developer's browser can reach
    loopback.
    """
    if request.method not in UNSAFE_METHODS:
        return None
    origin = request.headers.get("origin")
    if origin is not None:
        return None if origin == expected_origin(request) else "Origin does not match this site."
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site is not None:
        return None if fetch_site in ("same-origin", "none") else "Cross-site request refused."
    return "Send an Origin header with state-changing requests."
