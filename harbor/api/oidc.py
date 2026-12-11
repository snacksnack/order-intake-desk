"""Okta sign-in: authorization code + PKCE, then a server-side session (ADR 0013).

Authlib runs the handshake the way the ESP Migration Agent does: state, nonce and the PKCE verifier live in a short-
lived signed cookie scoped to /auth, and the ID token is validated against the issuer's JWKS (signature, aud, exp,
nonce). This module adds what a demo login tends to skip: the issuer is pinned to configuration, not to whatever the
discovery document says; a sign-in without a verified ID token is refused; the groups claim must map to at least one
role or no session is created; and the session itself lives in Postgres behind a random cookie, so sign-out and expiry
are enforced on the server.
"""

import logging
import re
import secrets
from datetime import UTC, datetime, timedelta

import httpx2
import psycopg
from authlib.integrations.starlette_client import OAuth, OAuthError
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from joserfc.errors import JoseError

from harbor.api.auth import SESSION_COOKIE, token_hash
from harbor.api.policy import roles_from_groups
from harbor.settings import Settings

SCOPES = "openid profile email groups"
TXN_COOKIE = "harbor_signin"
TXN_SECONDS = 600
LEEWAY_SECONDS = 60
AFTER_SIGN_IN = "/"          # the review screen (RC1-760); `next` may name one of its routes instead
NEXT_KEY = "next"
# The screen's own routes, exactly. Matched against the decoded value as a whole, so an external URL, a protocol-
# relative `//host`, a backslash, a percent sign (an encoded or double-encoded bypass), a query or a fragment never
# passes.
_NEXT = re.compile(r"^/(cases/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})?$")
log = logging.getLogger("harbor.auth")


def _signin_failed(status: int, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": "SIGN_IN_FAILED", "message": message})


def safe_next(value: object) -> str | None:
    """A supported local route to return to after sign-in, or None."""
    return value if isinstance(value, str) and len(value) <= 64 and _NEXT.fullmatch(value) else None


def oidc_router(settings: Settings, transport: httpx2.AsyncBaseTransport | None = None) -> APIRouter:
    """`transport` is a test-only seam for a mock identity provider; production passes None.

    Authlib's client is built on httpx2 (as is the anthropic SDK), so its transport and errors are httpx2 types."""
    client_kwargs = {"scope": SCOPES, "code_challenge_method": "S256"}
    if transport is not None:
        client_kwargs["transport"] = transport
    oauth = OAuth()
    oauth.register(
        name="okta",
        client_id=settings.oidc_client_id,
        client_secret=settings.oidc_client_secret,
        server_metadata_url=f"{settings.oidc_issuer}/.well-known/openid-configuration",
        client_kwargs=client_kwargs,
    )
    okta = oauth.create_client("okta")
    redirect_uri = f"{settings.public_origin}/auth/callback"
    secure = settings.public_origin.startswith("https://")
    router = APIRouter()

    @router.get("/auth/login")
    async def login(request: Request):
        request.session.clear()   # one sign-in attempt at a time; a stale attempt cannot be completed later
        # Kept with this sign-in transaction (the signed /auth cookie), never in a URL the identity provider echoes.
        target = safe_next(request.query_params.get(NEXT_KEY))
        if target is not None:
            request.session[NEXT_KEY] = target
        try:
            return await okta.authorize_redirect(request, redirect_uri)
        except httpx2.HTTPError as exc:
            raise _signin_failed(503, "The identity provider could not be reached.") from exc

    @router.get("/auth/callback")
    async def callback(request: Request):
        target = safe_next(request.session.get(NEXT_KEY)) or AFTER_SIGN_IN   # checked again: read before clearing
        try:
            token = await okta.authorize_access_token(
                request, leeway=LEEWAY_SECONDS,
                claims_options={"iss": {"essential": True, "value": settings.oidc_issuer},
                                "sub": {"essential": True}})
        except httpx2.HTTPError as exc:
            log.warning("sign-in failed: identity provider unreachable: %s", type(exc).__name__)
            raise _signin_failed(503, "The identity provider could not be reached.") from exc
        except (OAuthError, JoseError) as exc:
            # The reason goes to the server log only (never tokens or codes); the browser gets a generic answer.
            log.warning("sign-in failed: %s: %s %s", type(exc).__name__, getattr(exc, "error", ""),
                        getattr(exc, "description", "") or "")
            raise _signin_failed(401, "Sign-in could not be verified. Start again.") from exc
        finally:
            request.session.clear()
        claims = token.get("userinfo")
        if not claims or not claims.get("sub"):
            # Authlib only validates an ID token when one is returned; without it there is no verified identity.
            log.warning("sign-in failed: no verified ID token in the token response")
            raise _signin_failed(401, "The identity provider returned no verified ID token.")
        roles = roles_from_groups(claims.get("groups"), settings.groups)
        if not roles:
            got = claims.get("groups")
            # Okta omits the claim when the user is in no group the app's filter matches, so "absent" means either
            # no matching membership or no groups filter on the app.
            log.warning("sign-in refused: subject %s holds no Harbor group (groups claim %s; expected any of %s)",
                        claims["sub"], "absent: no matching membership, or no groups filter on the app"
                        if got is None else repr(got), sorted(settings.groups.values()))
            raise _signin_failed(403, "Your account is not in a Harbor group. Ask an administrator for access.")
        session_token = secrets.token_urlsafe(32)
        now = datetime.now(UTC)
        lifetime = timedelta(hours=settings.session_hours)
        with psycopg.connect(settings.database_url) as conn:
            conn.execute(
                "INSERT INTO sessions (token_sha256, issuer, subject, email, name, roles, scope, created_at, "
                "expires_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (token_hash(session_token), settings.oidc_issuer, claims["sub"], claims.get("email"),
                 claims.get("name"), sorted(roles), settings.scope, now, now + lifetime))
        response = RedirectResponse(target, status_code=303)
        response.set_cookie(SESSION_COOKIE, session_token, max_age=int(lifetime.total_seconds()), path="/",
                            httponly=True, secure=secure, samesite="lax")
        return response

    @router.post("/auth/logout")
    def logout(request: Request):
        """End this session on the server. Local only: the Okta session itself is not ended."""
        session_token = request.cookies.get(SESSION_COOKIE)
        if session_token:
            with psycopg.connect(settings.database_url) as conn:
                conn.execute("UPDATE sessions SET ended_at = now() WHERE token_sha256 = %s AND ended_at IS NULL",
                             (token_hash(session_token),))
        response = Response(status_code=204)
        response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, secure=secure, samesite="lax")
        return response

    return router
