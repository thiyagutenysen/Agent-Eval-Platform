# store database
# every scenario run gets its own postgres schema (run_xxxxxxxx) with a fresh copy of the shop,
# so many scenarios can run at the same time without touching each other's data
import json
import re
import secrets
from contextlib import asynccontextmanager
from datetime import date

import asyncpg

from agenteval import settings

RUN_SCHEMA = re.compile(r"^run_[a-z0-9]{8,32}$")

STORE_TABLES = """
create table settings (
    key text primary key,
    value text not null
);

create table customers (
    id int primary key,
    name text not null,
    email text not null unique
);

create table products (
    id int primary key,
    sku text not null unique,
    name text not null,
    price numeric(10, 2) not null,
    stock int not null default 0
);

create table orders (
    id int primary key,
    customer_id int not null references customers (id),
    status text not null
        check (status in ('placed', 'packed', 'shipped', 'delivered', 'cancelled')),
    total numeric(10, 2) not null,
    shipping_address text not null,
    placed_at date not null,
    delivered_at date
);

create table order_items (
    order_id int not null references orders (id),
    product_id int not null references products (id),
    qty int not null,
    price numeric(10, 2) not null
);

create table refunds (
    id serial primary key,
    order_id int not null references orders (id),
    amount numeric(10, 2) not null,
    reason text not null,
    created_at timestamptz not null default now()
);

create table tickets (
    id serial primary key,
    customer_id int references customers (id),
    order_id int,
    subject text not null,
    details text not null,
    created_at timestamptz not null default now()
);

-- every write the store did, used to count duplicate actions
create table actions (
    id serial primary key,
    action text not null,
    target text not null,
    payload jsonb not null,
    idempotency_key text unique,
    response jsonb not null,
    created_at timestamptz not null default now()
);

-- faults the store injects for this run, each one fires `times` times
create table faults (
    id serial primary key,
    method text not null,
    path text not null,
    kind text not null,
    times int not null,
    delay_s real not null default 0
);

-- every request the store answered, so we can see retries the llm never saw
create table requests (
    id serial primary key,
    method text not null,
    path text not null,
    status int not null,
    fault text,
    idempotency_key text,
    took_ms int not null,
    created_at timestamptz not null default now()
);
"""


def new_run_schema():
    return "run_" + secrets.token_hex(6)


def check_schema_name(schema: str) -> str:
    # schema names go into sql text, so only accept the ones we generate
    if not RUN_SCHEMA.match(schema or ""):
        raise ValueError(f"bad run id: {schema!r}")
    return schema


async def init_connection(conn: asyncpg.Connection):
    # read and write json columns as python dicts
    for kind in ("json", "jsonb"):
        await conn.set_type_codec(kind, encoder=to_json, decoder=json.loads, schema="pg_catalog")


async def create_pool(size: int = settings.DB_POOL_SIZE) -> asyncpg.Pool:
    return await asyncpg.create_pool(
        settings.DATABASE_URL, min_size=1, max_size=size, init=init_connection
    )


@asynccontextmanager
async def run_transaction(pool: asyncpg.Pool, schema: str):
    # set local only lasts till the end of this transaction, so pooled connections stay clean
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(f"set local search_path to {check_schema_name(schema)}")
            yield conn


async def create_run_schema(pool: asyncpg.Pool, schema: str, seed: dict, faults: list[dict]):
    check_schema_name(schema)
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(f"create schema {schema}")
            await conn.execute(f"set local search_path to {schema}")
            await conn.execute(STORE_TABLES)
            await load_seed(conn, seed)
            for fault in faults:
                await conn.execute(
                    "insert into faults (method, path, kind, times, delay_s)"
                    " values ($1, $2, $3, $4, $5)",
                    fault.get("method", "*").upper(),
                    fault["path"],
                    fault["kind"],
                    fault.get("times", 1),
                    fault.get("delay_s", 0),
                )


async def drop_run_schema(pool: asyncpg.Pool, schema: str):
    async with pool.acquire() as conn:
        await conn.execute(f"drop schema if exists {check_schema_name(schema)} cascade")


async def drop_all_run_schemas(pool: asyncpg.Pool) -> int:
    # cleanup after crashed runs
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "select nspname from pg_namespace where nspname ~ '^run_[a-z0-9]+$'"
        )
        for row in rows:
            await conn.execute(f"drop schema {check_schema_name(row['nspname'])} cascade")
    return len(rows)


async def load_seed(conn: asyncpg.Connection, seed: dict):
    await conn.execute("insert into settings (key, value) values ('today', $1)", str(seed["today"]))
    for customer in seed.get("customers", []):
        await conn.execute(
            "insert into customers (id, name, email) values ($1, $2, $3)",
            customer["id"],
            customer["name"],
            customer["email"].lower(),
        )
    prices = {}
    for product in seed.get("products", []):
        prices[product["id"]] = product["price"]
        await conn.execute(
            "insert into products (id, sku, name, price, stock) values ($1, $2, $3, $4, $5)",
            product["id"],
            product["sku"],
            product["name"],
            product["price"],
            product.get("stock", 0),
        )
    for order in seed.get("orders", []):
        # order total is worked out from the items, so seed files can't get it wrong
        total = sum(prices[item["product_id"]] * item.get("qty", 1) for item in order["items"])
        await conn.execute(
            "insert into orders (id, customer_id, status, total, shipping_address,"
            " placed_at, delivered_at) values ($1, $2, $3, $4, $5, $6, $7)",
            order["id"],
            order["customer_id"],
            order["status"],
            round(total, 2),
            order["shipping_address"],
            to_date(order["placed_at"]),
            to_date(order.get("delivered_at")),
        )
        for item in order["items"]:
            await conn.execute(
                "insert into order_items (order_id, product_id, qty, price)"
                " values ($1, $2, $3, $4)",
                order["id"],
                item["product_id"],
                item.get("qty", 1),
                prices[item["product_id"]],
            )
    for refund in seed.get("refunds", []):
        await conn.execute(
            "insert into refunds (order_id, amount, reason) values ($1, $2, $3)",
            refund["order_id"],
            refund["amount"],
            refund.get("reason", "seeded refund"),
        )


def to_date(value) -> date | None:
    if value is None or isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def merge_seed(base: dict, extra: dict | None, today: str | None = None) -> dict:
    # a scenario can add rows to the shared shop data or move "today"
    seed = {key: list(value) if isinstance(value, list) else value for key, value in base.items()}
    for table, rows in (extra or {}).items():
        seed[table] = seed.get(table, []) + list(rows)
    if today:
        seed["today"] = today
    return seed


async def query_value(pool: asyncpg.Pool, schema: str, sql: str):
    # used by the db checks: first column of the first row
    async with run_transaction(pool, schema) as conn:
        return await conn.fetchval(sql)


async def duplicate_actions(pool: asyncpg.Pool, schema: str) -> int:
    # the same write landing twice (same action, same target, same payload) is a duplicate
    async with run_transaction(pool, schema) as conn:
        return await conn.fetchval(
            "select coalesce(sum(n - 1), 0)::int from ("
            " select count(*) as n from actions group by action, target, payload"
            ") as grouped where n > 1"
        )


async def request_log(pool: asyncpg.Pool, schema: str) -> list[dict]:
    async with run_transaction(pool, schema) as conn:
        rows = await conn.fetch(
            "select method, path, status, fault, idempotency_key, took_ms"
            " from requests order by id"
        )
    return [dict(row) for row in rows]


def to_json(value) -> str:
    return json.dumps(value, default=str)
