"""Runtime configuration from the environment. Names are documented in .env.example; values never live in git."""

import os
from dataclasses import dataclass, field
from pathlib import Path

ROLES = ("viewer", "reviewer", "approver", "administrator")
DEFAULT_GROUPS = {role: f"harbor-{role}" for role in ROLES}
# The repository's build output, and the same place in the image (/app/web/dist).
DEFAULT_WEB_DIR = Path(__file__).resolve().parents[1] / "web" / "dist"


@dataclass(frozen=True)
class Settings:
    database_url: str
    s3_bucket: str
    s3_region: str
    s3_endpoint_url: str | None   # unset in AWS; set for the local S3 stand-in
    auth_mode: str                # "okta", "dev-local", or anything else (refuse every API call)
    # RC1-865: the endpoint presigned GETs are signed FOR when the browser reaches the store at a different
    # address than the app does (kind port-forward). It names a reachable service, never a public bucket;
    # unset, the browser uses s3_endpoint_url exactly as before. Data operations never use it.
    s3_public_endpoint_url: str | None = None
    scope: str = "harbor"         # the distributor every case and session belongs to (PRD section 4)
    public_origin: str | None = None          # e.g. https://orders.example; the OIDC redirect URI is built on it
    # Old hostnames that answer with a permanent redirect to public_origin (RC1-822): the site moved, links still work.
    redirect_hosts: tuple[str, ...] = ()
    oidc_issuer: str | None = None
    oidc_client_id: str | None = None
    oidc_client_secret: str | None = field(default=None, repr=False)
    session_secret: str | None = field(default=None, repr=False)   # signs the short-lived sign-in transaction cookie
    session_hours: int = 8
    groups: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_GROUPS))   # role -> Okta group name
    dev_roles: tuple[str, ...] = ("reviewer",)
    erp_url: str | None = None                # the ERP's order API; the worker reads live prices and stock from it
    erp_token: str | None = field(default=None, repr=False)   # the order desk's service token for that API
    # The sandbox's reset-only credential (RC1-774, ADR 0031): accepted only by its compare-and-set dataset reset, and
    # only for this scope's owner. Never the sandbox's admin token.
    erp_reset_token: str | None = field(default=None, repr=False)
    web_dir: str | None = None                # the built review screen (RC1-760); None serves the API alone
    # Adding and removing lines (RC1-763, ADR 0027). Off until the review screen shows added and removed lines:
    # a writable API must not run beside a screen that hides added lines or shows removed ones as active.
    line_edits: bool = False
    # Waking an idle worker (RC1-887, ADR 0052). The API posts to the URL after a write; the worker listens on the port
    # and stops polling when idle. Set both or neither: unset, the worker polls every POLL_SECONDS.
    worker_wake_url: str | None = None
    worker_wake_port: int | None = None

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ
        return cls(
            database_url=env["HARBOR_DATABASE_URL"],
            s3_bucket=env["HARBOR_S3_BUCKET"],
            s3_region=env.get("HARBOR_S3_REGION", "us-east-1"),
            s3_endpoint_url=env.get("HARBOR_S3_ENDPOINT_URL") or None,
            s3_public_endpoint_url=env.get("HARBOR_S3_PUBLIC_ENDPOINT_URL") or None,
            auth_mode=env.get("HARBOR_AUTH_MODE", ""),
            scope=env.get("HARBOR_SCOPE", "harbor"),
            public_origin=(env.get("HARBOR_PUBLIC_ORIGIN") or "").rstrip("/") or None,
            redirect_hosts=tuple(h.strip().lower() for h in env.get("HARBOR_REDIRECT_HOSTS", "").split(",")
                                 if h.strip()),
            oidc_issuer=(env.get("HARBOR_OIDC_ISSUER") or "").rstrip("/") or None,
            oidc_client_id=env.get("HARBOR_OIDC_CLIENT_ID") or None,
            oidc_client_secret=env.get("HARBOR_OIDC_CLIENT_SECRET") or None,
            session_secret=env.get("HARBOR_SESSION_SECRET") or None,
            session_hours=int(env.get("HARBOR_SESSION_HOURS", "8")),
            groups={role: env.get(f"HARBOR_OKTA_GROUP_{role.upper()}", default)
                    for role, default in DEFAULT_GROUPS.items()},
            dev_roles=tuple(r.strip() for r in env.get("HARBOR_DEV_ROLES", "reviewer").split(",") if r.strip()),
            erp_url=(env.get("HARBOR_ERP_URL") or "").rstrip("/") or None,
            erp_token=env.get("HARBOR_ERP_TOKEN") or None,
            erp_reset_token=env.get("HARBOR_ERP_RESET_TOKEN") or None,
            web_dir=env.get("HARBOR_WEB_DIR") or str(DEFAULT_WEB_DIR),
            line_edits=env.get("HARBOR_LINE_EDITS", "") == "1",
            worker_wake_url=env.get("HARBOR_WORKER_WAKE_URL") or None,
            worker_wake_port=int(env.get("HARBOR_WORKER_WAKE_PORT") or 0) or None,
        )
