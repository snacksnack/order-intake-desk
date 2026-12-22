"""Sandbox ERP HTTP API (RC1-748). Order API with a service token; admin API with a separate admin token.

    uv run uvicorn --factory sandbox_erp.app:create_app --port 8100
"""

import hashlib
import hmac
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from typing import Annotated

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from sandbox_erp import destination, faults
from sandbox_erp.contract import CAPABILITIES, OrderPayload
from sandbox_erp.db import MIGRATIONS, connect
from sandbox_erp.orders import Result, create_order, lookup_by_external_ref, lookup_by_key
from sandbox_erp.seed import SEEDED, current_dataset, sandbox_id, seed_named, seed_new_dataset
from sandbox_erp.settings import SandboxSettings


class FactChange(BaseModel):
    """A price change (customer_id, sku, unit_price) or a stock change (sku, on_hand), applied at once."""
    sku: str
    customer_id: str | None = None
    unit_price: Decimal | None = None
    on_hand: int | None = None


class DatasetReset(BaseModel):
    """The owner's compare-and-set reset (ADR 0031 section 4.2)."""
    dataset: str = Field(min_length=8, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
    expect_current: str = Field(min_length=1, max_length=100)
    owner: str = Field(min_length=1, max_length=200)


class FaultSpec(BaseModel):
    kind: str
    external_ref: str | None = None
    params: dict = {}
    times: int = 1


def _token_check(expected: str, authorization: str | None) -> None:
    supplied = (authorization or "").removeprefix("Bearer ")
    if not expected or not hmac.compare_digest(supplied.encode(), expected.encode()):
        raise HTTPException(401, {"code": "UNAUTHENTICATED", "message": "A valid token is required."})


def create_app(settings: SandboxSettings | None = None) -> FastAPI:
    settings = settings or SandboxSettings.from_env()
    app = FastAPI(title="Harbor sandbox ERP", docs_url=None, redoc_url=None, openapi_url=None)
    db = settings.database_url

    def service(authorization: Annotated[str | None, Header()] = None) -> None:
        _token_check(settings.api_token, authorization)

    def admin(authorization: Annotated[str | None, Header()] = None) -> None:
        _token_check(settings.admin_token, authorization)

    def resetter(authorization: Annotated[str | None, Header()] = None) -> None:
        """The reset-only credential: accepted by POST /admin/datasets and nothing else."""
        _token_check(settings.reset_token, authorization)

    def faults_admin(_: Annotated[None, Depends(admin)]) -> None:
        if not settings.faults_enabled:
            raise HTTPException(404, {"code": "NOT_FOUND", "message": "Fault controls are disabled."})

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        detail = exc.detail if isinstance(exc.detail, dict) else {"code": "ERROR", "message": str(exc.detail)}
        return JSONResponse(status_code=exc.status_code, content={"error": detail})

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError):
        problems = [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]
        return JSONResponse(status_code=400, content={"error": {
            "code": "INVALID_REQUEST", "message": "The request does not match the contract. Nothing was created.",
            "no_order_created": True, "problems": problems}})

    def respond(result: Result) -> JSONResponse:
        if result.hold_seconds:
            time.sleep(result.hold_seconds)   # the order is committed; the client should time out first
        return JSONResponse(status_code=result.status, content=result.body, headers=result.headers)

    # --- reference reads ----------------------------------------------------------------------------------------
    def dataset_meta(conn) -> dict:
        return conn.execute("SELECT id AS dataset, reference_version, catalog_version, price_version "
                            "FROM datasets WHERE retired_at IS NULL").fetchone()

    @app.get("/v1/capabilities")
    def capabilities(_: Annotated[None, Depends(service)]):
        with connect(db) as conn:
            return {**CAPABILITIES, "dataset": current_dataset(conn), "sandbox_id": sandbox_id(conn)}

    @app.get("/v1/customers/{customer_id}")
    def customer(customer_id: str, _: Annotated[None, Depends(service)]):
        with connect(db) as conn:
            meta = dataset_meta(conn)
            c = conn.execute("SELECT id, account_number, name FROM customers WHERE dataset = %s AND id = %s",
                             (meta["dataset"], customer_id)).fetchone()
            if c is None:
                raise HTTPException(404, {"code": "NOT_FOUND", "message": "No such customer."})
            addresses = conn.execute("SELECT id, label, lines, city, state, postal_code FROM addresses "
                                     "WHERE dataset = %s AND customer_id = %s ORDER BY id",
                                     (meta["dataset"], customer_id)).fetchall()
            return {**meta, "customer": {**c, "addresses": addresses}}

    @app.get("/v1/products/{sku}")
    def product(sku: str, _: Annotated[None, Depends(service)]):
        with connect(db) as conn:
            meta = dataset_meta(conn)
            p = conn.execute("SELECT sku, description, status, base_unit, price_unit, price_unit_size, packaging "
                             "FROM products WHERE dataset = %s AND sku = %s", (meta["dataset"], sku)).fetchone()
            if p is None:
                raise HTTPException(404, {"code": "NOT_FOUND", "message": "No such product."})
            return {**meta, "product": p}

    @app.get("/v1/prices/{customer_id}")
    def prices(customer_id: str, _: Annotated[None, Depends(service)]):
        with connect(db) as conn:
            meta = dataset_meta(conn)
            rows = conn.execute("SELECT sku, price_unit, unit_price::text, updated_at FROM prices "
                                "WHERE dataset = %s AND customer_id = %s ORDER BY sku",
                                (meta["dataset"], customer_id)).fetchall()
            return {**meta, "as_of": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "prices": [{**r, "updated_at": r["updated_at"].isoformat()} for r in rows]}

    @app.get("/v1/inventory")
    def inventory(_: Annotated[None, Depends(service)], sku: str | None = None):
        with connect(db) as conn:
            meta = dataset_meta(conn)
            rows = conn.execute("SELECT sku, on_hand, reserved, on_hand - reserved AS available FROM stock "
                                "WHERE dataset = %s AND (%s::text IS NULL OR sku = %s) ORDER BY sku",
                                (meta["dataset"], sku, sku)).fetchall()
            return {**meta, "as_of": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "levels": rows}

    # --- orders -------------------------------------------------------------------------------------------------
    def log_received(payload: OrderPayload, key: str | None, body: bytes) -> None:
        """Simulator-only ground truth (contract v1.2): the SHA-256 of the raw bytes received. Never returned by the
        order API."""
        with connect(db, autocommit=True) as conn:
            conn.execute("INSERT INTO received_requests (idempotency_key, dataset, external_ref, body_sha256) "
                         "VALUES (%s, %s, %s, %s)", (key, payload.dataset, payload.external_ref,
                                                     hashlib.sha256(body).hexdigest()))

    @app.post("/v1/orders")
    async def create(request: Request, payload: OrderPayload, _: Annotated[None, Depends(service)],
                     idempotency_key: Annotated[str | None, Header()] = None):
        body = await request.body()   # FastAPI already read and cached it to parse `payload`
        return await run_in_threadpool(create_sync, payload, idempotency_key, body)

    def create_sync(payload: OrderPayload, idempotency_key: str | None, body: bytes):
        log_received(payload, idempotency_key, body)
        if not idempotency_key or not 8 <= len(idempotency_key) <= 200:
            raise HTTPException(400, {"code": "IDEMPOTENCY_KEY_REQUIRED", "no_order_created": True,
                                      "message": "Send an Idempotency-Key header (8-200 characters)."})
        if settings.faults_enabled:
            with connect(db, autocommit=True) as conn:
                special = faults.take_special(conn, payload.external_ref)
            if special is not None:   # the same request processed twice at once: one order, one replay
                with ThreadPoolExecutor(2) as pool:
                    both = list(pool.map(lambda _: create_order(db, payload, idempotency_key, False), range(2)))
                with connect(db, autocommit=True) as conn:
                    faults.log(conn, special, payload.external_ref,
                               {"results": [{"status": r.status, "order_id": r.body.get("order_id")} for r in both]})
                return respond(both[0])
        return respond(create_order(db, payload, idempotency_key, settings.faults_enabled))

    @app.get("/v1/orders")
    def lookup(external_ref: str, dataset: str, _: Annotated[None, Depends(service)]):
        return respond(lookup_by_external_ref(db, dataset, external_ref))

    @app.get("/v1/idempotency/{key}")
    def by_key(key: str, dataset: str, _: Annotated[None, Depends(service)]):
        return respond(lookup_by_key(db, dataset, key))

    @app.get("/healthz")
    def healthz():
        return {"ok": True}   # liveness: never touches a dependency (RC1-863)

    @app.get("/readyz")
    def readyz():
        # Deliberately a local twin of harbor.db.readiness, not an import: the sandbox deploys as its own
        # service from its own image and must not depend on the application package (ADR 0005).
        required = {p.name for p in MIGRATIONS.glob("*.sql")}
        database = schema = False
        try:
            with psycopg.connect(db, connect_timeout=3, options="-c statement_timeout=2000") as conn:
                conn.execute("SELECT 1")
                database = True
                try:
                    applied = {name for (name,) in conn.execute("SELECT name FROM schema_migrations")}
                    schema = required <= applied
                except psycopg.Error:
                    conn.rollback()   # reachable, but the migrations table is missing or unreadable
        except psycopg.Error:
            pass
        return JSONResponse(status_code=200 if database and schema else 503,
                            content={"database": database, "schema": schema})

    # --- admin --------------------------------------------------------------------------------------------------
    @app.post("/admin/reset")
    def reset(_: Annotated[None, Depends(admin)]):
        """Retire the current dataset and seed a new one. Requests naming the old dataset are refused. An owned
        sandbox refuses it: only its owner's compare-and-set reset may change the current dataset."""
        if settings.reset_owner:
            raise HTTPException(409, {"code": "OWNED_USE_CAS", "message": "This sandbox has an owner; it resets "
                                      "only through POST /admin/datasets."})
        with connect(db, autocommit=True) as conn:
            return {"dataset": seed_new_dataset(conn)}

    @app.post("/admin/datasets")
    def seed_dataset(body: DatasetReset, _: Annotated[None, Depends(resetter)]):
        """Compare-and-set reset by the sandbox's one owner (ADR 0031 section 4.2). 201 SEEDED, 200 ALREADY_CURRENT,
        409 RETIRED_FOREVER or STALE_RESET (nothing written). Every answer names this sandbox and the current
        dataset."""
        if not settings.reset_owner or body.owner != settings.reset_owner:
            raise HTTPException(403, {"code": "NOT_OWNER", "message": "Only this sandbox's configured owner may "
                                      "reset it."})
        with connect(db, autocommit=True) as conn:
            code, detail = seed_named(conn, body.dataset, body.expect_current)
            identity = sandbox_id(conn)
        status = 201 if code == SEEDED else 200 if code == "ALREADY_CURRENT" else 409
        return JSONResponse(status_code=status, content={"code": code, "sandbox_id": identity,
                                                         **detail})

    @app.post("/admin/faults")
    def arm(spec: FaultSpec, _: Annotated[None, Depends(faults_admin)]):
        with connect(db, autocommit=True) as conn:
            try:
                fault_id = faults.arm(conn, spec.kind, spec.external_ref, spec.params, spec.times)
            except ValueError as exc:
                raise HTTPException(400, {"code": "UNKNOWN_FAULT", "message": str(exc)}) from exc
        return {"fault_id": fault_id}

    @app.post("/admin/facts")
    def change_fact(change: FactChange, _: Annotated[None, Depends(faults_admin)]):
        """Change a price or a stock level now (test and demo control, behind the fault gate)."""
        price = change.unit_price is not None and change.customer_id is not None and change.on_hand is None
        stock = change.on_hand is not None and change.unit_price is None and change.customer_id is None
        if price == stock or (price and change.unit_price <= 0) or (stock and change.on_hand < 0):
            raise HTTPException(400, {"code": "INVALID_REQUEST", "message": "Send customer_id, sku and a positive "
                                      "unit_price, or sku and a non-negative on_hand."})
        with connect(db, autocommit=True) as conn:
            try:
                truth = faults.change_fact(conn, current_dataset(conn), sku=change.sku,
                                           customer_id=change.customer_id, unit_price=change.unit_price,
                                           on_hand=change.on_hand)
            except LookupError as exc:
                raise HTTPException(404, {"code": "NOT_FOUND", "message": str(exc)}) from exc
        return truth

    @app.get("/admin/orders/view")
    def order_view(external_ref: str, _: Annotated[None, Depends(admin)], dataset: str | None = None):
        """A read-only page of what the ERP holds for one external reference (RC1-757): orders, lines, reservations,
        idempotency keys and every create request received. For people watching a demo; not part of the contract."""
        with connect(db) as conn:
            page = destination.render(conn, dataset or current_dataset(conn), external_ref)
        return HTMLResponse(page, headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
                                           "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})

    @app.get("/admin/fault-events")
    def fault_events(_: Annotated[None, Depends(faults_admin)]):
        with connect(db) as conn:
            return {"events": faults.events(conn)}

    return app
