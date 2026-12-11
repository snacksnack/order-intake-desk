"""The review screen's built assets, served from the API's own origin (RC1-760, ADR 0026).

Same origin on purpose: the session cookie, SameSite and the Origin check on writes stay exactly as they are, and the
screen needs no CORS of its own. Only the bucket is another origin, and only for fetching an original's bytes.

Routes exist only when a built `index.html` is present (`HARBOR_WEB_DIR`); without one the API runs alone.
- `/` and `/cases/{uuid}`: `index.html`, never cached (it names the hashed assets of this build).
- `/assets/{name}`: the hashed build output, cached for a year; `/assets/pdfjs-<version>/{name}`: pdf.js's standard
  fonts (pdf.js needs a folder URL). Nothing else is served.

Every response carries a restrictive CSP. HTML and assets carry the screen's policy (`screen_csp`); a module worker
takes its policy from its own script's response, so the PDF worker runs under the same one. Everything else (JSON,
redirects, errors) gets `default-src 'none'`.

What the policy does and does not do: scripts, styles, fonts and images come from this origin only; fetches go to this
origin and the bucket's presigned-URL origin only; nothing may frame the screen. Trusted Types makes the designated
injection sinks (innerHTML and the like, script URLs such as `new Worker(url)`) refuse plain strings: the only policy
allowed is `harbor-pdf-worker`, which accepts exactly the bundled worker URL, and there is no default policy. That
stops an accidental HTML sink from running; it does not make every rendering operation safe, so untrusted text is
still rendered as text nodes only, and a source scan refuses the HTML sinks outright (web/src/test/sinks.test.ts).
"""

import re
import uuid
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response

WORKER_POLICY = "harbor-pdf-worker"
ASSET_CACHE = "public, max-age=31536000, immutable"
API_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
FONT_DIR = re.compile(r"^pdfjs-\d+\.\d+\.\d+$")   # pdf.js standard fonts: /assets/pdfjs-<version>/<file>
COMMON = {"Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY", "Cross-Origin-Opener-Policy": "same-origin"}


def screen_csp(bucket_origin: str) -> str:
    return "; ".join((
        "default-src 'none'",
        "script-src 'self'",
        "style-src 'self'",
        "img-src 'self' blob:",
        "font-src 'self'",
        f"connect-src 'self' {bucket_origin}",
        "worker-src 'self'",
        "frame-ancestors 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "object-src 'none'",
        "require-trusted-types-for 'script'",
        f"trusted-types {WORKER_POLICY}",
    ))


def web_dir(configured: str | None) -> Path | None:
    """The built screen, or None when there is none to serve."""
    if not configured:
        return None
    root = Path(configured)
    return root if (root / "index.html").is_file() else None


def install(app: FastAPI, root: Path | None, bucket_origin: str | None) -> None:
    """Add the screen's routes (when built) and the security headers (always)."""
    csp = screen_csp(bucket_origin) if root is not None and bucket_origin else None

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        is_screen = getattr(request.state, "screen", False)
        response.headers["Content-Security-Policy"] = csp if (is_screen and csp) else API_CSP
        for name, value in COMMON.items():
            response.headers.setdefault(name, value)
        return response

    if root is None or csp is None:
        return
    assets = (root / "assets").resolve()
    index = root / "index.html"

    def page(request: Request) -> FileResponse:
        request.state.screen = True
        return FileResponse(index, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})

    @app.get("/", include_in_schema=False)
    def home(request: Request):
        return page(request)

    @app.get("/cases/{case_id}", include_in_schema=False)
    def case_page(request: Request, case_id: uuid.UUID):
        return page(request)

    def serve(request: Request, folder: Path, name: str) -> Response:
        path = (folder / name).resolve()
        if path.parent != folder or not path.is_file():
            raise HTTPException(404, {"code": "NOT_FOUND", "message": "No such asset."})
        request.state.screen = True
        return FileResponse(path, headers={"Cache-Control": ASSET_CACHE})

    @app.get("/assets/{name}", include_in_schema=False)
    def asset(request: Request, name: str) -> Response:
        return serve(request, assets, name)

    @app.get("/assets/{folder}/{name}", include_in_schema=False)
    def font(request: Request, folder: str, name: str) -> Response:
        if not FONT_DIR.match(folder):
            raise HTTPException(404, {"code": "NOT_FOUND", "message": "No such asset."})
        return serve(request, assets / folder, name)
