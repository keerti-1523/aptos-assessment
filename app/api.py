"""HTTP layer: thin FastAPI wrapper around Service. No business logic lives here."""
from __future__ import annotations

import json
import os
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from .rules import RuleError
from .service import Conflict, NotFound, Service, timings

service: Service | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global service
    service = Service(os.environ.get("DATABASE_URL", "postgresql://postgres@localhost:5432/promo"),
                      pool_size=int(os.environ.get("DB_POOL_SIZE", "10")))
    for attempt in range(30):  # wait for Postgres on cold start
        try:
            service.migrate()
            break
        except Exception:
            if attempt == 29:
                raise
            time.sleep(1)
    service.start_version_listener()
    yield
    service.close()


# Native OpenTelemetry auto-instrumentation (new in FastAPI 0.165) is explicitly off: this
# project reports no telemetry, and leaving it on breaks under some opentelemetry-api builds
# (see docs/DESIGN.md's README note / git history for the observed crash).
app = FastAPI(title="Promotion & pricing engine", lifespan=lifespan,
              telemetry={"tracing": False, "metrics": False, "logs": False})


class RuleSetIn(BaseModel):
    rules: list[dict]


class QuoteIn(BaseModel):
    customer_id: str | None = None
    lines: list[dict]


class OrderIn(BaseModel):
    quote_id: str


class ReturnIn(BaseModel):
    line_ids: list[str]


@app.exception_handler(NotFound)
async def _not_found(_: Request, e: NotFound):
    return JSONResponse(status_code=404, content={"error": "NOT_FOUND", "detail": str(e)})


@app.exception_handler(Conflict)
async def _conflict(_: Request, e: Conflict):
    return JSONResponse(status_code=409, content={"error": e.code, "detail": e.detail})


@app.exception_handler(RuleError)
@app.exception_handler(ValueError)
async def _invalid(_: Request, e: Exception):
    return JSONResponse(status_code=422, content={"error": "INVALID", "detail": str(e)})


@app.get("/health")
def health():
    with service.pool.connection() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok", "replica": os.environ.get("REPLICA_ID", "local")}


@app.post("/rulesets", status_code=201)
def publish(body: RuleSetIn):
    return service.publish(body.rules)


def fast_json(body: dict, status_code: int = 200) -> Response:
    """The engine's output is already plain JSON types; skip FastAPI's recursive jsonable_encoder,
    which profiling showed costs ~20-30% of a quote request."""
    return Response(json.dumps(body, separators=(",", ":")), status_code=status_code, media_type="application/json")


@app.post("/quotes", status_code=201)
def create_quote(body: QuoteIn, x_min_version: int | None = Header(None)):
    resp = fast_json(service.quote(body.lines, body.customer_id, min_version=x_min_version), 201)
    resp.headers["Server-Timing"] = f"engine;dur={timings.engine_ms:.2f}, db;dur={timings.db_ms:.2f}"
    return resp


@app.get("/quotes/{quote_id}")
def get_quote(quote_id: str):
    return fast_json(service.get_quote(quote_id))


@app.get("/quotes/{quote_id}/replay")
def replay_quote(quote_id: str):
    return fast_json(service.replay_quote(quote_id))


@app.post("/orders", status_code=201)
def create_order(body: OrderIn, idempotency_key: str = Header(...)):
    status, out = service.create_order(body.quote_id, idempotency_key)
    return JSONResponse(status_code=status, content=out)


@app.post("/orders/{order_id}/confirm")
def confirm(order_id: str):
    return service.confirm_order(order_id)


@app.post("/orders/{order_id}/cancel")
def cancel(order_id: str):
    return service.cancel_order(order_id)


@app.post("/orders/{order_id}/returns")
def returns(order_id: str, body: ReturnIn):
    return service.return_lines(order_id, body.line_ids)
