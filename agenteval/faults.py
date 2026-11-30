# fault injection for the store api
# a scenario lists faults like
#   {method: POST, path: "^/orders/\d+/refunds$", kind: timeout_after_commit, times: 1}
# and the store plays them on the matching requests of that one run only.
# the fault plan lives in the run's own schema, so the store stays stateless
import asyncio
import logging
import time

import asyncpg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from opentelemetry import trace

from agenteval import settings, store_db

logger = logging.getLogger(__name__)

# what each kind of fault does
# error_500            -> answers 500 and does nothing
# rate_limit           -> answers 429 with Retry-After: 1 and does nothing
# bad_gateway          -> answers 502 with an html page instead of json
# timeout              -> does nothing and answers too late, the tool gives up first
# timeout_after_commit -> does the work (the write lands in the db) but answers too late.
#                         a careless retry here is how agents refund people twice
# slow                 -> waits delay_s, then answers normally
FAULT_KINDS = {"error_500", "rate_limit", "bad_gateway", "timeout", "timeout_after_commit", "slow"}


async def take_fault(pool: asyncpg.Pool, schema: str, method: str, path: str) -> dict | None:
    # pick the first matching fault that still has shots left, and use one up.
    # parallel tool calls hit the same fault row at the same time, so they queue for it
    # (for update). skip locked here once let one of two parallel calls through a
    # "store is down" fault, the cassette drift check caught it
    async with store_db.run_transaction(pool, schema) as conn:
        row = await conn.fetchrow(
            "update faults set times = times - 1 where id = ("
            "  select id from faults"
            "  where times > 0 and (method = $1 or method = '*') and $2 ~ path"
            "  order by id limit 1 for update"
            ") returning kind, delay_s",
            method,
            path,
        )
    return dict(row) if row else None


async def log_request(pool, schema, request: Request, status: int, fault: str | None, took_ms):
    async with store_db.run_transaction(pool, schema) as conn:
        await conn.execute(
            "insert into requests (method, path, status, fault, idempotency_key, took_ms)"
            " values ($1, $2, $3, $4, $5, $6)",
            request.method,
            request.url.path,
            status,
            fault,
            request.headers.get("idempotency-key"),
            took_ms,
        )


def late_by(fault: dict) -> float:
    # a timeout has to be longer than the tool's own timeout, or it isn't a timeout
    return fault["delay_s"] or settings.TOOL_TIMEOUT_S + 1


def add_fault_injection(app: FastAPI):
    @app.middleware("http")
    async def inject_faults(request: Request, call_next):
        schema = request.headers.get("x-run-id", "")
        if not store_db.RUN_SCHEMA.match(schema):
            # no run id, the endpoint itself will answer 400
            return await call_next(request)

        started = time.perf_counter()
        pool = request.app.state.pool
        try:
            fault = await take_fault(pool, schema, request.method, request.url.path)
        except asyncpg.UndefinedTableError:
            return JSONResponse({"detail": "no such run, was its schema dropped?"}, status_code=404)
        kind = fault["kind"] if fault else None
        if kind:
            logger.info(
                "injecting %s on %s %s (%s)", kind, request.method, request.url.path, schema
            )
            trace.get_current_span().set_attribute("fault.kind", kind)

        late = 0.0
        if kind is None:
            response = await call_next(request)
        elif kind == "error_500":
            response = JSONResponse({"detail": "internal server error"}, status_code=500)
        elif kind == "rate_limit":
            response = JSONResponse(
                {"detail": "too many requests, slow down"},
                status_code=429,
                headers={"Retry-After": "1"},
            )
        elif kind == "bad_gateway":
            response = PlainTextResponse(
                "<html><body><h1>502 Bad Gateway</h1></body></html>", status_code=502
            )
        elif kind == "timeout":
            response = JSONResponse({"detail": "gateway timeout"}, status_code=504)
            late = late_by(fault)
        elif kind == "timeout_after_commit":
            response = await call_next(request)
            late = late_by(fault)
        elif kind == "slow":
            await asyncio.sleep(fault["delay_s"])
            response = await call_next(request)
        else:
            response = JSONResponse({"detail": f"unknown fault kind {kind}"}, status_code=500)

        # log before the late wait, the client hangs up during it and that cancels us
        took_ms = int((time.perf_counter() - started + late) * 1000)
        await log_request(pool, schema, request, response.status_code, kind, took_ms)
        if late:
            await asyncio.sleep(late)
        return response
