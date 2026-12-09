"""Intake API (RC1-741): upload a PDF or paste order text; read the resulting case."""

import uuid
from typing import Annotated

import psycopg
from fastapi import Depends, FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from harbor.api.auth import actor
from harbor.intake.service import (
    PDF_MEDIA_TYPE,
    TEXT_MEDIA_TYPE,
    IntakeRejected,
    Limits,
    accept,
    get_case,
    validate_paste,
    validate_upload,
)
from harbor.reference import load_reference
from harbor.settings import Settings
from harbor.storage import ObjectStore
from harbor.worker import ResumeRefused, resume


class PastedOrder(BaseModel):
    text: str


def create_app(settings: Settings | None = None, store: ObjectStore | None = None, hook=None) -> FastAPI:
    settings = settings or Settings.from_env()
    app = FastAPI(title="Order Intake Desk", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.store = store or ObjectStore(settings)
    app.state.limits = Limits.from_profile(load_reference().profile)
    app.state.hook = hook

    @app.middleware("http")
    async def request_id(request: Request, call_next):
        request.state.request_id = str(uuid.uuid4())
        response = await call_next(request)
        response.headers["X-Request-Id"] = request.state.request_id
        return response

    @app.exception_handler(IntakeRejected)
    async def rejected(request: Request, exc: IntakeRejected):
        return JSONResponse(status_code=exc.status, content={"error": {"code": exc.code, "message": exc.message}})

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        detail = exc.detail if isinstance(exc.detail, dict) else {"code": "ERROR", "message": str(exc.detail)}
        return JSONResponse(status_code=exc.status_code, content={"error": detail})

    def _key(value: str | None) -> str:
        if not value or not 8 <= len(value) <= 200:
            raise IntakeRejected(400, "IDEMPOTENCY_KEY_REQUIRED",
                                 "Send an Idempotency-Key header (8-200 characters), reused only when retrying.")
        return value

    def _respond(request: Request, result) -> JSONResponse:
        case = get_case(settings.database_url, result.case_id)
        return JSONResponse(status_code=200 if result.replayed else 201,
                            content={"replayed": result.replayed, "case": case})

    # Handlers are sync on purpose: FastAPI runs them in its thread pool, so blocking S3 and Postgres calls never
    # stall the event loop.
    @app.post("/api/intakes")
    def upload(request: Request, file: Annotated[UploadFile, File()], who: Annotated[str, Depends(actor)],
               idempotency_key: Annotated[str | None, Header()] = None):
        key = _key(idempotency_key)
        data = file.file.read(app.state.limits.max_file_bytes + 1)
        pages = validate_upload(data, file.filename or "", app.state.limits)
        result = accept(settings.database_url, app.state.store, actor=who, idempotency_key=key, channel="upload",
                        data=data, media_type=PDF_MEDIA_TYPE, pages=pages, filename=file.filename,
                        declared_type=file.content_type, request_id=request.state.request_id, hook=app.state.hook)
        return _respond(request, result)

    @app.post("/api/intakes/paste")
    def paste(request: Request, body: PastedOrder, who: Annotated[str, Depends(actor)],
              idempotency_key: Annotated[str | None, Header()] = None):
        key = _key(idempotency_key)
        data = validate_paste(body.text, app.state.limits)
        result = accept(settings.database_url, app.state.store, actor=who, idempotency_key=key, channel="paste",
                        data=data, media_type=TEXT_MEDIA_TYPE, pages=None, filename=None,
                        declared_type="text/plain", request_id=request.state.request_id, hook=app.state.hook)
        return _respond(request, result)

    @app.get("/api/cases/{case_id}")
    def read_case(case_id: uuid.UUID, who: Annotated[str, Depends(actor)]):
        case = get_case(settings.database_url, str(case_id))
        if case is None:
            raise HTTPException(404, {"code": "NOT_FOUND", "message": "No such case."})
        return {"case": case}

    @app.post("/api/cases/{case_id}/resume")
    def resume_case(case_id: uuid.UUID, who: Annotated[str, Depends(actor)]):
        """Requeue a technical hold (provider error, malformed output, lost worker). Same run, same budget."""
        try:
            resume(settings.database_url, str(case_id))
        except ResumeRefused as exc:
            raise HTTPException(exc.status, {"code": exc.code, "message": exc.message}) from exc
        return JSONResponse(status_code=202, content={"case": get_case(settings.database_url, str(case_id))})

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/readyz")
    def readyz():
        try:
            with psycopg.connect(settings.database_url, connect_timeout=3) as conn:
                conn.execute("SELECT 1")
            db = True
        except psycopg.Error:
            db = False
        s3 = app.state.store.ready()
        return JSONResponse(status_code=200 if db and s3 else 503, content={"database": db, "object_store": s3})

    return app
