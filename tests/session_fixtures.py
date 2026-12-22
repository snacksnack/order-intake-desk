"""Short-lived synthetic sessions for CI (RC1-866): rows in the sessions table, in exactly the shape a real Okta
sign-in writes (harbor.api.oidc), inserted with the harness's own database credentials.

This is an external test harness, not a bypass: the app ships no seeding endpoint or flag, and it authenticates a
seeded cookie through the very same lookup as a real one (cookie -> token_sha256 -> live, unexpired, in-scope row).
Seed only disposable databases — the per-run test database here, the throwaway cluster database in kind CI — never
a deployed environment's.
"""

import secrets
from datetime import UTC, datetime, timedelta

import psycopg

from harbor.api.auth import token_hash
from harbor.settings import ROLES

ISSUER = "urn:harbor:ci-session-fixture"   # self-identifying in the table; the issuer column is informational


def seed_session(database_url: str, roles: list[str], *, scope: str = "harbor", subject: str | None = None,
                 email: str = "ci@harbor.example", name: str = "CI Fixture", minutes: int = 15) -> str:
    """Insert a session and return the harbor_session cookie value. Short-lived by default. The sessions table's
    own check forbids an already-expired row; a refusal test ages a valid one instead."""
    unknown = set(roles) - set(ROLES)
    if unknown:
        raise ValueError(f"unknown roles: {sorted(unknown)}")
    if minutes <= 0:
        raise ValueError("minutes must be positive")
    token = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    with psycopg.connect(database_url) as conn:
        conn.execute(
            "INSERT INTO sessions (token_sha256, issuer, subject, email, name, roles, scope, created_at, "
            "expires_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (token_hash(token), ISSUER, subject or f"ci-{secrets.token_hex(6)}", email, name, sorted(roles),
             scope, now, now + timedelta(minutes=minutes)))
    return token
