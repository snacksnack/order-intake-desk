"""Who is calling. Fails closed.

Okta OIDC lands with approval (RC1-747). Until then the only mode is "dev-local": requests from the machine
itself act as one fixed local user. Any other setting, including an unset variable, refuses every API call.
"""

from fastapi import HTTPException, Request

LOOPBACK = {"127.0.0.1", "::1", "testclient"}   # "testclient" is the in-process ASGI test transport
DEV_ACTOR = "dev:local"


def actor(request: Request) -> str:
    mode = request.app.state.settings.auth_mode
    host = request.client.host if request.client else None
    if mode == "dev-local" and host in LOOPBACK:
        return DEV_ACTOR
    raise HTTPException(status_code=401, detail={"code": "UNAUTHENTICATED", "message": "Sign-in required."})
