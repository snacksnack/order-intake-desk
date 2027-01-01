"""Intake API (RC1-741): upload a PDF or paste order text; read the resulting case. Auth and roles: RC1-758."""

import uuid
from typing import Annotated

from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel
from starlette.middleware.sessions import SessionMiddleware

from harbor.api.auth import Principal, check_config, cross_site_refusal, require
from harbor.api.oidc import TXN_COOKIE, TXN_SECONDS, oidc_router
from harbor.api.policy import Capability
from harbor.api.web import install as install_web
from harbor.api.web import web_dir
from harbor.approval import ApprovalRefused, Confirmation, approve, preview
from harbor.conflict_resolution import ConflictResolutionRefused
from harbor.conflict_resolution import renew as renew_verification
from harbor.conflict_resolution import resolve as resolve_conflicts
from harbor.conflict_resolution import state as conflict_state
from harbor.conflict_resolution import verify as verify_conflicts
from harbor.datasets import DatasetRefused, HttpSandboxControl
from harbor.datasets import bind as bind_dataset
from harbor.datasets import complete as complete_dataset_reset
from harbor.datasets import reset as reset_dataset
from harbor.datasets import state as dataset_state
from harbor.db import MIGRATIONS, readiness
from harbor.diagnostics import field_path
from harbor.dispatch_control import DispatchControlRefused
from harbor.dispatch_control import control as dispatch_control
from harbor.dispatch_control import state as dispatch_state
from harbor.evidence import EvidenceRefused, case_evidence
from harbor.inbox import InboxRefused, list_cases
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
from harbor.link_decisions import DecisionRefused, decide
from harbor.originals import OriginalRefused, mint_link
from harbor.reference import load_reference
from harbor.rejection import RejectionRefused, reject
from harbor.revisions import RevisionRefused, carry_forward, revalidate, revise
from harbor.screen_data import ScreenDataRefused, case_sources, reference_display
from harbor.settings import Settings
from harbor.storage import ObjectStore
from harbor.submission_resume import SubmissionResumeRefused
from harbor.submission_resume import resume as resume_submission
from harbor.timeline import TimelineRefused
from harbor.timeline import page as timeline_page
from harbor.wake import ring_soon
from harbor.worker import ResumeRefused, resume

Creator = Annotated[Principal, Depends(require(Capability.INTAKE_CREATE))]
Reader = Annotated[Principal, Depends(require(Capability.CASE_READ))]
Resumer = Annotated[Principal, Depends(require(Capability.CASE_RESUME))]
Revalidator = Annotated[Principal, Depends(require(Capability.CASE_REVALIDATE))]
Corrector = Annotated[Principal, Depends(require(Capability.CASE_CORRECT))]
Approver = Annotated[Principal, Depends(require(Capability.CASE_APPROVE))]
Rejecter = Annotated[Principal, Depends(require(Capability.CASE_REJECT))]
Decider = Annotated[Principal, Depends(require(Capability.CASE_DECIDE))]
SubmissionResumer = Annotated[Principal, Depends(require(Capability.SUBMISSION_RESUME))]
Operator = Annotated[Principal, Depends(require(Capability.ADMIN_OPERATE))]


class PastedOrder(BaseModel):
    text: str


class RevalidateRequest(BaseModel):
    revision: int    # the revision the caller looked at; refused unless it is still current


class RevisionRequest(BaseModel):
    revision: int              # the revision the caller corrected; refused (409 with a diff) unless still current
    corrections: list[dict]    # typed corrections, checked by harbor.corrections (ADR 0018)


class CarryForwardRequest(BaseModel):
    revision: int              # the approved revision the reviewer is carrying forward; refused unless still current
    reason: str                # why a replacement should be decided (3-500 characters); kept on the revision


class ApproveRequest(BaseModel):
    revision: int              # the revision the approver reviewed
    report_id: int             # the validation report they saw
    payload_sha256: str        # the business payload hash from the preview
    client_request_id: str     # 8-200 characters; reused only to retry this same request


class RejectRequest(BaseModel):
    revision: int | None = None   # the current revision of a draft; null for a pre-draft hold (no revision exists)
    reason: str                   # why the request is rejected (3-500 characters); kept with the rejection
    client_request_id: str        # 8-200 characters; reused only to retry this same request


class DecisionRequest(BaseModel):
    decision: str                       # apply_amendment, dismiss_amendment, refer_external, confirm_same_po,
                                        # reject_same_po or close_repeat (harbor.link_decisions)
    revisions: dict                     # {this, logical}: the two revision numbers the link compared
    reason: str                         # 3-500 characters; kept with the decision
    evidence: list[dict] | None = None  # quotes or notes (required to rule on a collision)
    corrections: list[dict] | None = None   # apply_amendment only: the RC1-746 batch, as instructions or selections
    client_request_id: str              # 8-200 characters; reused only to retry this same request


class DispatchControlRequest(BaseModel):
    reason: str                # 3-500 characters after trimming
    client_request_id: str     # 8-200 characters; reused only to retry this same request


class DatasetBindRequest(BaseModel):
    reason: str
    client_request_id: str


class DatasetResetRequest(BaseModel):
    reason: str
    client_request_id: str
    acknowledge_current: str | None = None   # the sandbox's current dataset, when it differs from the bound one
    supersedes: int | None = None            # the pending reset to give up, after the sandbox refused it


class ConflictVerifyRequest(BaseModel):
    reason: str                # 3-500 characters after trimming; kept with the episode
    client_request_id: str     # 8-200 characters; reused only to retry this same request


class ConflictResolveRequest(BaseModel):
    reason: str                # 3-500 characters after trimming; kept with the resolution
    client_request_id: str     # 8-200 characters; reused only to retry this same request
    conflict_ids: list[int]    # the open conflicts the caller reviewed (GET .../conflicts); the server re-checks them


class ResumeSubmissionRequest(BaseModel):
    reason: str                # why it is safe to continue (3-500 characters); kept with the resume record
    client_request_id: str     # 8-200 characters; reused only to retry this same request


def create_app(settings: Settings | None = None, store: ObjectStore | None = None, hook=None,
               idp_transport=None, sandbox_control=None) -> FastAPI:
    """`hook`, `idp_transport` and `sandbox_control` are test-only seams (fault injection, mock identity provider, a
    stand-in sandbox for the dataset reset)."""
    settings = settings or Settings.from_env()
    check_config(settings)
    app = FastAPI(title="Order Intake Desk", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.store = store or ObjectStore(settings)
    app.state.limits = Limits.from_profile(load_reference().profile)
    app.state.hook = hook
    if sandbox_control is None and settings.erp_url and settings.erp_token and settings.erp_reset_token:
        sandbox_control = HttpSandboxControl(settings.erp_url, settings.erp_token, settings.erp_reset_token)
    app.state.sandbox_control = sandbox_control

    @app.middleware("http")
    async def request_id(request: Request, call_next):
        request.state.request_id = str(uuid.uuid4())
        response = await call_next(request)
        response.headers["X-Request-Id"] = request.state.request_id
        return response

    if settings.worker_wake_url:
        @app.middleware("http")
        async def wake_worker(request: Request, call_next):
            # RC1-887: any write may have queued work, and it has committed by now. An error still rings: the failure
            # may have come after the commit. Only a caller refused by auth cannot wake the worker.
            status = 500
            try:
                response = await call_next(request)
                status = response.status_code
                return response
            finally:
                if (request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path.startswith("/api/")
                        and status not in (401, 403)):
                    ring_soon(settings.worker_wake_url)

    @app.middleware("http")
    async def data_not_markup(request: Request, call_next):
        # RC1-762: API answers carry untrusted document text as JSON strings. Never sniffed into markup, never cached
        # (they hold document text, and a link answer holds a bearer URL).
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.middleware("http")
    async def same_origin_writes(request: Request, call_next):
        reason = cross_site_refusal(request)
        if reason is not None:
            return JSONResponse(status_code=403, content={"error": {"code": "CROSS_SITE", "message": reason}})
        return await call_next(request)

    # RC1-760: the built review screen on this origin, and security headers on every response. Installed after the
    # other middleware, so it wraps them and its headers reach their refusals too.
    screen = web_dir(settings.web_dir)
    install_web(app, screen, app.state.store.link_origin() if screen is not None else None)

    if settings.auth_mode == "okta":
        app.include_router(oidc_router(settings, idp_transport))
        # Holds only the in-flight sign-in (state, nonce, PKCE verifier); the session itself is server-side.
        app.add_middleware(SessionMiddleware, secret_key=settings.session_secret, session_cookie=TXN_COOKIE,
                           max_age=TXN_SECONDS, path="/auth", same_site="lax",
                           https_only=settings.public_origin.startswith("https://"))

    if settings.redirect_hosts and settings.public_origin:
        # RC1-822: added last, so it runs first. Only the listed hosts redirect; Fly's health checks reach the machine
        # by address, not by these names. 308 keeps the method, so nothing is replayed as a GET.
        @app.middleware("http")
        async def moved(request: Request, call_next):
            host = (request.headers.get("host") or "").split(":")[0].lower()
            if host in settings.redirect_hosts:
                query = f"?{request.url.query}" if request.url.query else ""
                return RedirectResponse(f"{settings.public_origin}{request.url.path}{query}", status_code=308)
            return await call_next(request)

    @app.exception_handler(IntakeRejected)
    async def rejected(request: Request, exc: IntakeRejected):
        return JSONResponse(status_code=exc.status, content={"error": {"code": exc.code, "message": exc.message}})

    @app.exception_handler(RevisionRefused)
    async def revision_refused(request: Request, exc: RevisionRefused):
        error = {"code": exc.code, "message": exc.message, **(exc.detail or {})}
        if exc.current is not None and "current_revision" not in error:
            error["current_revision"] = {"number": exc.current}
        return JSONResponse(status_code=exc.status, content={"error": error})

    @app.exception_handler(ApprovalRefused)
    async def approval_refused(request: Request, exc: ApprovalRefused):
        return JSONResponse(status_code=exc.status,
                            content={"error": {"code": exc.code, "message": exc.message, **(exc.detail or {})}})

    @app.exception_handler(RejectionRefused)
    async def rejection_refused(request: Request, exc: RejectionRefused):
        return JSONResponse(status_code=exc.status,
                            content={"error": {"code": exc.code, "message": exc.message, **(exc.detail or {})}})

    @app.exception_handler(DecisionRefused)
    async def decision_refused(request: Request, exc: DecisionRefused):
        return JSONResponse(status_code=exc.status,
                            content={"error": {"code": exc.code, "message": exc.message, **(exc.detail or {})}})

    @app.exception_handler(DispatchControlRefused)
    async def dispatch_control_refused(request: Request, exc: DispatchControlRefused):
        return JSONResponse(status_code=exc.status,
                            content={"error": {"code": exc.code, "message": exc.message, **(exc.detail or {})}})

    @app.exception_handler(DatasetRefused)
    async def dataset_refused(request: Request, exc: DatasetRefused):
        return JSONResponse(status_code=exc.status,
                            content={"error": {"code": exc.code, "message": exc.message, **(exc.detail or {})}})

    @app.exception_handler(ConflictResolutionRefused)
    async def conflict_resolution_refused(request: Request, exc: ConflictResolutionRefused):
        return JSONResponse(status_code=exc.status,
                            content={"error": {"code": exc.code, "message": exc.message, **(exc.detail or {})}})

    @app.exception_handler(SubmissionResumeRefused)
    async def submission_resume_refused(request: Request, exc: SubmissionResumeRefused):
        return JSONResponse(status_code=exc.status,
                            content={"error": {"code": exc.code, "message": exc.message, **(exc.detail or {})}})

    @app.exception_handler(OriginalRefused)
    async def original_refused(request: Request, exc: OriginalRefused):
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after is not None else None
        return JSONResponse(status_code=exc.status, headers=headers,
                            content={"error": {"code": exc.code, "message": exc.message}})

    @app.exception_handler(InboxRefused)
    async def inbox_refused(request: Request, exc: InboxRefused):
        return JSONResponse(status_code=exc.status, content={"error": {"code": exc.code, "message": exc.message}})

    @app.exception_handler(EvidenceRefused)
    async def evidence_refused(request: Request, exc: EvidenceRefused):
        return JSONResponse(status_code=exc.status, content={"error": {"code": exc.code, "message": exc.message}})

    @app.exception_handler(ScreenDataRefused)
    async def screen_data_refused(request: Request, exc: ScreenDataRefused):
        return JSONResponse(status_code=exc.status, content={"error": {"code": exc.code, "message": exc.message}})

    @app.exception_handler(TimelineRefused)
    async def timeline_refused(request: Request, exc: TimelineRefused):
        return JSONResponse(status_code=exc.status, content={"error": {"code": exc.code, "message": exc.message}})

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError):
        # ADR 0032: where and what kind, never the value. FastAPI's default body echoes `input`, which is the whole
        # request body when a required field is missing.
        fields = [{"loc": field_path(e.get("loc", ()), e.get("type")), "type": e.get("type")}
                  for e in exc.errors()[:20]]
        return JSONResponse(status_code=422, content={"error": {
            "code": "INVALID_REQUEST", "message": "The request does not match what this endpoint accepts.",
            "fields": fields}})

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
        case = get_case(settings.database_url, result.case_id, settings.scope)
        # A replay or a repeat delivery of identical bytes (RC1-745) creates nothing: 200 with the existing case.
        return JSONResponse(status_code=200 if result.replayed or result.repeat_of else 201,
                            content={"replayed": result.replayed, "repeat_of": result.repeat_of, "case": case})

    # Handlers are sync on purpose: FastAPI runs them in its thread pool, so blocking S3 and Postgres calls never
    # stall the event loop.
    @app.post("/api/intakes")
    def upload(request: Request, file: Annotated[UploadFile, File()], who: Creator,
               idempotency_key: Annotated[str | None, Header()] = None):
        key = _key(idempotency_key)
        data = file.file.read(app.state.limits.max_file_bytes + 1)
        pages = validate_upload(data, file.filename or "", app.state.limits)
        result = accept(settings.database_url, app.state.store, actor=who.actor, scope=who.scope, idempotency_key=key,
                        channel="upload",
                        data=data, media_type=PDF_MEDIA_TYPE, pages=pages, filename=file.filename,
                        declared_type=file.content_type, request_id=request.state.request_id, hook=app.state.hook)
        return _respond(request, result)

    @app.post("/api/intakes/paste")
    def paste(request: Request, body: PastedOrder, who: Creator,
              idempotency_key: Annotated[str | None, Header()] = None):
        key = _key(idempotency_key)
        data = validate_paste(body.text, app.state.limits)
        result = accept(settings.database_url, app.state.store, actor=who.actor, scope=who.scope, idempotency_key=key,
                        channel="paste",
                        data=data, media_type=TEXT_MEDIA_TYPE, pages=None, filename=None,
                        declared_type="text/plain", request_id=request.state.request_id, hook=app.state.hook)
        return _respond(request, result)

    @app.get("/api/cases")
    def inbox(who: Reader, state: Annotated[str | None, Query(max_length=40)] = None,
              q: Annotated[str | None, Query(max_length=200)] = None,
              sort: Annotated[str, Query(max_length=10)] = "oldest", include_retired: bool = False,
              limit: Annotated[int | None, Query()] = None,
              cursor: Annotated[str | None, Query(max_length=500)] = None):
        """The review inbox (RC1-818, ADR 0047): this scope's cases, oldest first by default, with customer or
        Unresolved, PO or Missing, state, blocker count and last activity. Read-only; keyset paged."""
        return list_cases(settings.database_url, who.scope, state=state, query=q, sort=sort,
                          include_retired=include_retired, limit=limit, cursor=cursor)

    @app.get("/api/cases/{case_id}")
    def read_case(case_id: uuid.UUID, who: Reader):
        case = get_case(settings.database_url, str(case_id), who.scope)
        if case is None:
            raise HTTPException(404, {"code": "NOT_FOUND", "message": "No such case."})
        return {"case": case}

    @app.get("/api/cases/{case_id}/evidence")
    def read_evidence(case_id: uuid.UUID, who: Reader, revision: Annotated[int | None, Query(ge=1)] = None):
        """Every evidence reference of one revision (default: the current one), resolved to its locator (RC1-762).
        No URLs: an original is opened through the link endpoint, one click at a time."""
        return case_evidence(settings.database_url, str(case_id), scope=who.scope, revision=revision)

    @app.get("/api/cases/{case_id}/timeline")
    def read_timeline(case_id: uuid.UUID, who: Reader, cursor: Annotated[str | None, Query(max_length=1000)] = None,
                      limit: Annotated[int | None, Query()] = None):
        """The case's audit timeline (RC1-750, ADR 0029): append-only records in event timestamp order, which is
        not causal or commit order. The first page captures a snapshot that later pages read through the cursor;
        it expires (410 CURSOR_EXPIRED). Reading it writes only that temporary snapshot."""
        return timeline_page(settings.database_url, str(case_id), scope=who.scope, actor=who.actor, cursor=cursor,
                             limit=limit)

    @app.get("/api/cases/{case_id}/sources")
    def read_sources(case_id: uuid.UUID, who: Reader):
        """Every original a correction on this case may quote, with its parsed segments (RC1-760): own originals
        back transcriptions; originals granted by an applied amendment back instructions only."""
        return case_sources(settings.database_url, str(case_id), who.scope)

    @app.get("/api/reference/{version}")
    def read_reference(version: str, who: Reader):
        """Display and selection fields of one reference version (RC1-760): products, customers, addresses. An
        allow-list, never prices. The screen asks for the version the case's revision pinned."""
        if who.scope != settings.scope:   # the reference set is this deployment's; another scope sees nothing
            raise ScreenDataRefused(404, "NOT_FOUND", "No such reference version.")
        return reference_display(version)

    @app.post("/api/cases/{case_id}/originals/{sha256}/link")
    def original_link(request: Request, case_id: uuid.UUID, sha256: str, who: Reader):
        """A presigned GET for one original this case holds or was granted (RC1-762, ADR 0025). POST because it
        writes the audit row; the row is committed before the URL is returned."""
        return mint_link(settings.database_url, app.state.store, str(case_id), sha256, scope=who.scope,
                         actor=who.actor, request_id=request.state.request_id)

    @app.post("/api/cases/{case_id}/resume")
    def resume_case(case_id: uuid.UUID, who: Resumer):
        """Requeue a technical hold (provider error, malformed output, lost worker). Same run, same budget."""
        if get_case(settings.database_url, str(case_id), who.scope) is None:   # scope never changes after intake
            raise HTTPException(404, {"code": "NOT_FOUND", "message": "No such case."})
        try:
            resume(settings.database_url, str(case_id), actor=who.actor)
        except ResumeRefused as exc:
            raise HTTPException(exc.status, {"code": exc.code, "message": exc.message}) from exc
        case = get_case(settings.database_url, str(case_id), who.scope)
        return JSONResponse(status_code=202, content={"case": case})

    @app.post("/api/cases/{case_id}/revalidate")
    def revalidate_case(case_id: uuid.UUID, body: RevalidateRequest, who: Revalidator, request: Request):
        """Queue a fresh validation of the current revision against live ERP facts (RC1-759). The worker writes a
        new report; the draft and earlier reports are untouched. 202 with the job, pending or newly queued."""
        if get_case(settings.database_url, str(case_id), who.scope) is None:
            raise HTTPException(404, {"code": "NOT_FOUND", "message": "No such case."})
        job = revalidate(settings.database_url, str(case_id), expected_revision=body.revision, actor=who.actor,
                         request_id=request.state.request_id)
        return JSONResponse(status_code=202, content={"validation_job": job})

    @app.post("/api/cases/{case_id}/revisions")
    def correct_case(case_id: uuid.UUID, body: RevisionRequest, who: Corrector):
        """Record a batch of evidenced corrections as one new revision (RC1-746, ADR 0018). 201 with the revision
        and its queued validation; 409 STALE_REVISION with the current revision and a field-level diff."""
        if get_case(settings.database_url, str(case_id), who.scope) is None:
            raise HTTPException(404, {"code": "NOT_FOUND", "message": "No such case."})
        out = revise(settings.database_url, str(case_id), expected_revision=body.revision, actor=who.actor,
                     corrections=body.corrections, line_edits=settings.line_edits)
        return JSONResponse(status_code=201, content={"revision": out})

    @app.post("/api/cases/{case_id}/carry-forward")
    def carry_forward_case(case_id: uuid.UUID, body: CarryForwardRequest, who: Corrector):
        """After a verified no-create rejection reopened the case (RC1-767, ADR 0022): carry the approved revision
        forward as a new revision that cites the rejection, and validate it afresh. 201 with the revision; 409
        CARRY_FORWARD not pending, STALE_REVISION, or REOPEN_BLOCKED_BY_CONFLICT."""
        if get_case(settings.database_url, str(case_id), who.scope) is None:
            raise HTTPException(404, {"code": "NOT_FOUND", "message": "No such case."})
        out = carry_forward(settings.database_url, str(case_id), expected_revision=body.revision, actor=who.actor,
                            reason=body.reason)
        return JSONResponse(status_code=201, content={"revision": out})

    @app.get("/api/cases/{case_id}/approval")
    def approval_preview(case_id: uuid.UUID, who: Reader):
        """What approving would commit (RC1-747, ADR 0019): readiness, the exact business payload and its hash, the
        revision and report it comes from, evidence and warnings, and any existing approval. Advisory: approval
        repeats every check under its locks."""
        out = preview(settings.database_url, str(case_id), who.scope)
        if out is None:
            raise HTTPException(404, {"code": "NOT_FOUND", "message": "No such case."})
        return out

    @app.post("/api/cases/{case_id}/approve")
    def approve_case(request: Request, case_id: uuid.UUID, body: ApproveRequest, who: Approver):
        """Approve the exact revision (RC1-747): the approval, the immutable submission intent and its job commit
        together. 201 new; 200 replay or the same revision already approved; 409/422 refusals write nothing."""
        status, out = approve(settings.database_url, str(case_id), scope=who.scope, actor=who.actor,
                              confirmation=Confirmation(body.revision, body.report_id, body.payload_sha256,
                                                        body.client_request_id),
                              request_id=request.state.request_id, hook=app.state.hook)
        return JSONResponse(status_code=status, content=out)

    @app.post("/api/cases/{case_id}/reject")
    def reject_case(request: Request, case_id: uuid.UUID, body: RejectRequest, who: Rejecter):
        """Reject an unsubmitted case (RC1-764, ADR 0023): from draft_ready (its current revision), technical_hold or
        needs_manual. Its queued and held jobs are cancelled and its PO released, in one transaction with the event.
        201 new; 200 exact replay; 409/422 refusals write nothing."""
        status, out = reject(settings.database_url, str(case_id), scope=who.scope, actor=who.actor,
                             revision=body.revision, reason=body.reason, client_request_id=body.client_request_id,
                             request_id=request.state.request_id, hook=app.state.hook)
        return JSONResponse(status_code=status, content=out)

    @app.post("/api/cases/{case_id}/links/{link_id}/decision")
    def decide_link(request: Request, case_id: uuid.UUID, link_id: int, body: DecisionRequest, who: Decider):
        """Decide the secondary case's latest link (RC1-761, ADR 0024): apply or dismiss an amendment, refer a
        change to a submitted order, confirm or reject a PO collision, or close a now-equal repeat. It names the two
        revisions the link compared. 201 new; 200 exact replay; 409 STALE_DECISION or LINK_DECIDED; refusals write
        nothing."""
        status, out = decide(settings.database_url, str(case_id), link_id, scope=who.scope, actor=who.actor,
                             decision=body.decision, revisions=body.revisions, reason=body.reason,
                             evidence=body.evidence, corrections=body.corrections,
                             client_request_id=body.client_request_id, request_id=request.state.request_id,
                             hook=app.state.hook, line_edits=settings.line_edits)
        return JSONResponse(status_code=status, content=out)

    @app.post("/api/submissions/{intent_id}/resume")
    def resume_held_submission(intent_id: uuid.UUID, body: ResumeSubmissionRequest, who: SubmissionResumer):
        """Continue a held or exhausted submission's same intent (RC1-749): same job, key and bytes, a new budget
        window, never before the destination's own wait. 201 resumed; 200 replay or already resumed."""
        status, out = resume_submission(settings.database_url, str(intent_id), scope=who.scope, actor=who.actor,
                                        reason=body.reason, client_request_id=body.client_request_id)
        return JSONResponse(status_code=status, content=out)

    @app.get("/api/submissions/{intent_id}/conflicts")
    def read_conflicts(intent_id: uuid.UUID, who: Reader):
        """The PO's open and resolved submission conflicts, the verification budget, and what the evidence proves
        now (RC1-777, ADR 0028). Advisory: resolve re-checks everything under its locks."""
        return conflict_state(settings.database_url, str(intent_id), scope=who.scope)

    @app.post("/api/submissions/{intent_id}/conflicts/verify")
    def verify_submission_conflicts(request: Request, intent_id: uuid.UUID, body: ConflictVerifyRequest,
                                    who: Operator):
        """Ask for fresh evidence: a lookup-only verification episode (at most nine lookups in 30 minutes, shared
        by everyone). 201 opened; 200 joined, exhausted or replayed. Never a POST."""
        status, out = verify_conflicts(settings.database_url, str(intent_id), scope=who.scope, actor=who.actor,
                                       reason=body.reason, client_request_id=body.client_request_id,
                                       request_id=request.state.request_id)
        return JSONResponse(status_code=status, content=out)

    @app.post("/api/submissions/{intent_id}/conflicts/verify/renew")
    def renew_submission_verification(request: Request, intent_id: uuid.UUID, body: ConflictVerifyRequest,
                                      who: Operator):
        """Open a new verification budget after the current window closed. Explicit and audited; never automatic.
        201 renewed; 200 replayed; 409 BUDGET_NOT_EXHAUSTED while the window is open."""
        status, out = renew_verification(settings.database_url, str(intent_id), scope=who.scope, actor=who.actor,
                                         reason=body.reason, client_request_id=body.client_request_id,
                                         request_id=request.state.request_id)
        return JSONResponse(status_code=status, content=out)

    @app.post("/api/submissions/{intent_id}/conflicts/resolve")
    def resolve_submission_conflicts(request: Request, intent_id: uuid.UUID, body: ConflictResolveRequest,
                                     who: Operator):
        """Record that the evidence proves the order was created, closing the named conflicts. The server derives
        the outcome; there is no override and no "not created". 201 resolved; 200 already resolved or replayed;
        409 UNRESOLVED (with codes), EVIDENCE_CHANGED or REQUEST_ID_REUSED. Never reopens, resumes or sends."""
        status, out = resolve_conflicts(settings.database_url, str(intent_id), scope=who.scope, actor=who.actor,
                                        reason=body.reason, client_request_id=body.client_request_id,
                                        conflict_ids=body.conflict_ids, request_id=request.state.request_id,
                                        hook=app.state.hook or (lambda _: None))
        return JSONResponse(status_code=status, content=out)

    @app.get("/api/admin/dispatch")
    def read_dispatch(who: Reader):
        """Whether submission dispatch is paused in the caller's scope (RC1-772), with the event in force and the
        submit jobs a pause is holding."""
        return dispatch_state(settings.database_url, scope=who.scope)

    @app.post("/api/admin/dispatch/pause")
    def pause_dispatch(request: Request, body: DispatchControlRequest, who: Operator):
        """Pause dispatch in the caller's scope (RC1-772, ADR 0030): once this commits, no new POST is authorized,
        same-key retries included. A request authorized earlier may still reach the ERP. Lookups and decisions from
        evidence continue. 201 paused; 200 exact replay; 409 ALREADY_PAUSED or REQUEST_ID_REUSED."""
        status, out = dispatch_control(settings.database_url, "pause", scope=who.scope, actor=who.actor,
                                       reason=body.reason, client_request_id=body.client_request_id,
                                       request_id=request.state.request_id)
        return JSONResponse(status_code=status, content=out)

    @app.post("/api/admin/dispatch/resume")
    def resume_dispatch(request: Request, body: DispatchControlRequest, who: Operator):
        """Resume dispatch in the caller's scope: committed intents only, with their stored bytes and keys; budgets,
        windows and destination waits are not reset. 201 resumed; 200 exact replay; 409 NOT_PAUSED or
        REQUEST_ID_REUSED."""
        status, out = dispatch_control(settings.database_url, "resume", scope=who.scope, actor=who.actor,
                                       reason=body.reason, client_request_id=body.client_request_id,
                                       request_id=request.state.request_id)
        return JSONResponse(status_code=status, content=out)

    def _sandbox():
        if app.state.sandbox_control is None:
            raise DatasetRefused(503, "SANDBOX_NOT_CONFIGURED", "The sandbox reset credential is not configured; "
                                 "nothing was recorded.")
        return app.state.sandbox_control

    def _dataset_hook():
        return app.state.hook or (lambda _: None)

    @app.get("/api/admin/dataset")
    def read_dataset(who: Reader):
        """The demo dataset (RC1-774, ADR 0031): the bound dataset and epoch, whether it is open for approval, the
        head event with its seeding calls and answers, and what the sandbox reports now when it answers."""
        return dataset_state(settings.database_url, app.state.sandbox_control)

    @app.post("/api/admin/dataset-bind")
    def bind_demo_dataset(request: Request, body: DatasetBindRequest, who: Operator):
        """Bind epoch 1 to the sandbox's current dataset, once, while nothing is bound. Refused (nothing written) if
        any open submission names another dataset. 201 bound; 200 exact replay."""
        status, out = bind_dataset(settings.database_url, _sandbox(), scope=who.scope, owner_scope=settings.scope,
                                   actor=who.actor, reason=body.reason, client_request_id=body.client_request_id,
                                   request_id=request.state.request_id, hook=_dataset_hook())
        return JSONResponse(status_code=status, content=out)

    @app.post("/api/admin/dataset-reset")
    def reset_demo_dataset(request: Request, body: DatasetResetRequest, who: Operator):
        """Reset the demo dataset: record a new epoch (retiring the old one for every approval and dispatch), then ask
        the sandbox to seed a fresh dataset. 201 the new epoch is open; 202 recorded, seeding pending; 200 exact
        replay (no new call). Never resumes, reopens, releases, confirms or resolves anything."""
        status, out = reset_dataset(settings.database_url, _sandbox(), scope=who.scope, owner_scope=settings.scope,
                                    actor=who.actor, reason=body.reason, client_request_id=body.client_request_id,
                                    acknowledge_current=body.acknowledge_current, supersedes=body.supersedes,
                                    request_id=request.state.request_id, hook=_dataset_hook())
        return JSONResponse(status_code=status, content=out)

    @app.post("/api/admin/dataset-reset/{event_id}/complete")
    def complete_demo_dataset_reset(request: Request, event_id: int, body: DatasetBindRequest, who: Operator):
        """Finish a pending reset: open its epoch from a recorded positive answer, or make one more seeding call
        with the stored values (at most eight per reset). 201 open; 202 still pending; 200 exact replay."""
        status, out = complete_dataset_reset(settings.database_url, _sandbox(), event_id, scope=who.scope,
                                             owner_scope=settings.scope, actor=who.actor, reason=body.reason,
                                             client_request_id=body.client_request_id,
                                             request_id=request.state.request_id, hook=_dataset_hook())
        return JSONResponse(status_code=status, content=out)

    @app.get("/api/me")
    def me(who: Reader):
        return who.public()

    @app.get("/healthz")
    def healthz():
        return {"ok": True}   # liveness: never touches a dependency (RC1-863)

    @app.get("/readyz")
    def readyz():
        db, schema = readiness(settings.database_url, MIGRATIONS)
        s3 = app.state.store.ready()
        return JSONResponse(status_code=200 if db and s3 and schema else 503,
                            content={"database": db, "object_store": s3, "schema": schema})

    return app
