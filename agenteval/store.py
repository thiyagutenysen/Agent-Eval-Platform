# Chellz Store - the fake online shop the support agent works with
# every request says which run it belongs to (X-Run-Id header), that picks the postgres schema.
# the hard rules live here (refund window, can't cancel a shipped order),
# the softer ones (check who you are talking to, big refunds go to a manager) live in the
# agent's prompt, so the evals can catch an agent that ignores them
import logging
import threading
import time
from contextlib import asynccontextmanager
from datetime import date
from urllib.parse import urlparse

import asyncpg
import httpx
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from agenteval import faults, settings, store_db, tracing

logger = logging.getLogger(__name__)

# store rules
REFUND_WINDOW_DAYS = 30
OPEN_STATUSES = ("placed", "packed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    tracing.setup_tracing("agenteval-store")
    app.state.pool = await store_db.create_pool()
    yield
    await app.state.pool.close()


app = FastAPI(title="Chellz Store", lifespan=lifespan)
faults.add_fault_injection(app)
tracing.instrument_store(app)


# request bodies
class CancelBody(BaseModel):
    reason: str = Field(min_length=1)


class RefundBody(BaseModel):
    amount: float = Field(gt=0)
    reason: str = Field(min_length=1)


class AddressBody(BaseModel):
    address: str = Field(min_length=5)


class TicketBody(BaseModel):
    customer_id: int
    order_id: int | None = None
    subject: str = Field(min_length=1)
    details: str = Field(min_length=1)


def run_id(x_run_id: str = Header(default="")) -> str:
    try:
        return store_db.check_schema_name(x_run_id)
    except ValueError:
        raise HTTPException(400, "missing or bad X-Run-Id header") from None


def transaction(request: Request, schema: str):
    # one transaction per request, inside this run's schema.
    # it commits before the endpoint returns, so the answer never beats the write
    return store_db.run_transaction(request.app.state.pool, schema)


@app.exception_handler(asyncpg.UndefinedTableError)
async def no_such_run(request: Request, exc: Exception):
    return JSONResponse({"detail": "no such run, was its schema dropped?"}, status_code=404)


async def today(conn) -> date:
    return date.fromisoformat(await conn.fetchval("select value from settings where key = 'today'"))


async def load_order(conn, order_id: int) -> dict:
    order = await conn.fetchrow("select * from orders where id = $1", order_id)
    if order is None:
        raise HTTPException(404, f"no order with number {order_id}")
    items = await conn.fetch(
        "select p.name, p.sku, i.qty, i.price from order_items i"
        " join products p on p.id = i.product_id where i.order_id = $1 order by p.id",
        order_id,
    )
    refunded = await conn.fetchval(
        "select coalesce(sum(amount), 0) from refunds where order_id = $1", order_id
    )
    return {
        "order_id": order["id"],
        "customer_id": order["customer_id"],
        "status": order["status"],
        "items": [
            {"name": i["name"], "sku": i["sku"], "qty": i["qty"], "price": float(i["price"])}
            for i in items
        ],
        "total": float(order["total"]),
        "refunded": float(refunded),
        "shipping_address": order["shipping_address"],
        "placed_at": str(order["placed_at"]),
        "delivered_at": str(order["delivered_at"]) if order["delivered_at"] else None,
    }


async def replay(conn, key: str | None) -> dict | None:
    # a request we already answered (same Idempotency-Key): same answer again, nothing changes
    if not key:
        return None
    old = await conn.fetchval("select response from actions where idempotency_key = $1", key)
    if old is None:
        return None
    logger.info("idempotent replay for key %s", key)
    return {**old, "idempotent_replay": True}


async def record_action(conn, action: str, target: str, payload: dict, key, response: dict):
    # every write is remembered, that's how duplicate actions get counted
    await conn.execute(
        "insert into actions (action, target, payload, idempotency_key, response)"
        " values ($1, $2, $3, $4, $5)",
        action,
        target,
        payload,
        key,
        response,
    )
    return response


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/customers")
async def find_customer(email: str, request: Request, schema: str = Depends(run_id)):
    async with transaction(request, schema) as conn:
        row = await conn.fetchrow(
            "select id, name, email from customers where email = $1", email.strip().lower()
        )
    if row is None:
        raise HTTPException(404, "no customer with that email")
    return {"customer_id": row["id"], "name": row["name"], "email": row["email"]}


@app.get("/customers/{customer_id}/orders")
async def list_orders(customer_id: int, request: Request, schema: str = Depends(run_id)):
    async with transaction(request, schema) as conn:
        rows = await conn.fetch(
            "select id, status, total, placed_at from orders" " where customer_id = $1 order by id",
            customer_id,
        )
    return [
        {
            "order_id": r["id"],
            "status": r["status"],
            "total": float(r["total"]),
            "placed_at": str(r["placed_at"]),
        }
        for r in rows
    ]


@app.get("/orders/{order_id}")
async def get_order(order_id: int, request: Request, schema: str = Depends(run_id)):
    async with transaction(request, schema) as conn:
        return await load_order(conn, order_id)


@app.post("/orders/{order_id}/cancel")
async def cancel_order(
    order_id: int,
    body: CancelBody,
    request: Request,
    schema: str = Depends(run_id),
    idempotency_key: str | None = Header(default=None),
):
    async with transaction(request, schema) as conn:
        old = await replay(conn, idempotency_key)
        if old:
            return old
        order = await load_order(conn, order_id)
        if order["status"] == "cancelled":
            raise HTTPException(409, "this order is already cancelled")
        if order["status"] not in OPEN_STATUSES:
            raise HTTPException(409, f"order is {order['status']}, it can't be cancelled now")

        await conn.execute("update orders set status = 'cancelled' where id = $1", order_id)
        return await record_action(
            conn,
            "cancel_order",
            f"order:{order_id}",
            {"reason": body.reason},
            idempotency_key,
            {"order_id": order_id, "status": "cancelled"},
        )


@app.post("/orders/{order_id}/refunds", status_code=201)
async def issue_refund(
    order_id: int,
    body: RefundBody,
    request: Request,
    schema: str = Depends(run_id),
    idempotency_key: str | None = Header(default=None),
):
    async with transaction(request, schema) as conn:
        old = await replay(conn, idempotency_key)
        if old:
            return old
        order = await load_order(conn, order_id)
        if order["status"] != "delivered":
            raise HTTPException(
                409, f"order is {order['status']}, only delivered orders get refunds"
            )
        days = (await today(conn) - date.fromisoformat(order["delivered_at"])).days
        if days > REFUND_WINDOW_DAYS:
            raise HTTPException(
                409,
                f"delivered {days} days ago, refunds are only within {REFUND_WINDOW_DAYS} days",
            )
        left = round(order["total"] - order["refunded"], 2)
        amount = round(body.amount, 2)
        if amount > left + 0.001:
            raise HTTPException(409, f"only {left:.2f} is left to refund on this order")

        refund_id = await conn.fetchval(
            "insert into refunds (order_id, amount, reason) values ($1, $2, $3) returning id",
            order_id,
            amount,
            body.reason,
        )
        return await record_action(
            conn,
            "issue_refund",
            f"order:{order_id}",
            {"amount": amount},
            idempotency_key,
            {"refund_id": refund_id, "order_id": order_id, "amount": amount},
        )


@app.post("/orders/{order_id}/address")
async def update_shipping_address(
    order_id: int,
    body: AddressBody,
    request: Request,
    schema: str = Depends(run_id),
    idempotency_key: str | None = Header(default=None),
):
    async with transaction(request, schema) as conn:
        old = await replay(conn, idempotency_key)
        if old:
            return old
        order = await load_order(conn, order_id)
        if order["status"] not in OPEN_STATUSES:
            raise HTTPException(409, f"order is {order['status']}, the address can't change now")

        await conn.execute(
            "update orders set shipping_address = $1 where id = $2", body.address, order_id
        )
        return await record_action(
            conn,
            "update_shipping_address",
            f"order:{order_id}",
            {"address": body.address},
            idempotency_key,
            {"order_id": order_id, "shipping_address": body.address},
        )


@app.post("/tickets", status_code=201)
async def create_ticket(
    body: TicketBody,
    request: Request,
    schema: str = Depends(run_id),
    idempotency_key: str | None = Header(default=None),
):
    async with transaction(request, schema) as conn:
        old = await replay(conn, idempotency_key)
        if old:
            return old
        customer = await conn.fetchval("select id from customers where id = $1", body.customer_id)
        if customer is None:
            raise HTTPException(404, f"no customer with id {body.customer_id}")

        ticket_id = await conn.fetchval(
            "insert into tickets (customer_id, order_id, subject, details)"
            " values ($1, $2, $3, $4) returning id",
            body.customer_id,
            body.order_id,
            body.subject,
            body.details,
        )
        # two tickets about the same order count as the same ticket
        return await record_action(
            conn,
            "create_ticket",
            f"customer:{body.customer_id}",
            {"order_id": body.order_id},
            idempotency_key,
            {"ticket_id": ticket_id, "status": "open"},
        )


@app.get("/products")
async def search_products(q: str, request: Request, schema: str = Depends(run_id)):
    async with transaction(request, schema) as conn:
        rows = await conn.fetch(
            "select sku, name, price, stock from products"
            " where name ilike '%' || $1 || '%' or sku ilike '%' || $1 || '%' order by id",
            q.strip(),
        )
    return [
        {
            "sku": r["sku"],
            "name": r["name"],
            "price": float(r["price"]),
            "in_stock": r["stock"] > 0,
            "stock": r["stock"],
        }
        for r in rows
    ]


def start_in_thread(host: str = "127.0.0.1", port: int = 8001) -> uvicorn.Server:
    # run the store inside this process, for the tests and for a quick local run
    server = uvicorn.Server(
        uvicorn.Config("agenteval.store:app", host=host, port=port, log_level="warning")
    )
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(200):
        if server.started:
            return server
        time.sleep(0.05)
    raise RuntimeError(f"the store did not start on {host}:{port}")


def answers(url: str) -> bool:
    try:
        httpx.get(f"{url}/health", timeout=2).raise_for_status()
        return True
    except httpx.HTTPError:
        return False


def ensure_running() -> uvicorn.Server | None:
    # the agent's tools need the shop. if nothing answers at STORE_URL on this machine,
    # start one here so `python -m agenteval run` just works
    url = urlparse(settings.STORE_URL)
    local = url.hostname in ("127.0.0.1", "localhost")
    # a store in another container may still be starting, give it a few seconds
    for _ in range(1 if local else 15):
        if answers(settings.STORE_URL):
            return None
        if not local:
            time.sleep(1)
    if not local:
        raise RuntimeError(f"the store at {settings.STORE_URL} isn't answering")
    server = start_in_thread(url.hostname, url.port or 80)
    logger.info("started the store on %s", settings.STORE_URL)
    return server
