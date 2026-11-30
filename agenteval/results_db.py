# run history in postgres (schema "eval"), for the api and its page.
# the committed baselines in results/ are separate, ci doesn't need a database that survives
import asyncpg

from agenteval import store_db

TABLES = """
create schema if not exists eval;

create table if not exists eval.runs (
    id serial primary key,
    agent text not null,
    model text not null,
    mode text not null,
    repeats int not null,
    git_sha text,
    started_at timestamptz not null,
    finished_at timestamptz not null,
    summary jsonb not null,
    scenarios jsonb not null
);

create table if not exists eval.results (
    id serial primary key,
    run_id int not null references eval.runs (id) on delete cascade,
    scenario text not null,
    scenario_version int not null,
    repeat int not null,
    status text not null,
    passed boolean not null,
    checks jsonb not null,
    metrics jsonb not null,
    tool_calls jsonb not null,
    replies jsonb not null,
    store_requests jsonb not null,
    error text
);

create index if not exists results_by_run on eval.results (run_id);
"""


async def ensure_tables(pool: asyncpg.Pool):
    async with pool.acquire() as conn:
        await conn.execute(TABLES)


async def save(run: dict, pool: asyncpg.Pool | None = None) -> int:
    own_pool = pool is None
    if own_pool:
        pool = await store_db.create_pool(1)
    try:
        await ensure_tables(pool)
        async with pool.acquire() as conn:
            async with conn.transaction():
                run_id = await conn.fetchval(
                    "insert into eval.runs (agent, model, mode, repeats, git_sha, started_at,"
                    " finished_at, summary, scenarios)"
                    " values ($1, $2, $3, $4, $5, $6::text::timestamptz, $7::text::timestamptz,"
                    " $8, $9) returning id",
                    run["agent"],
                    run["model"],
                    run["mode"],
                    run["repeats"],
                    run["git_sha"],
                    run["started_at"],
                    run["finished_at"],
                    run["summary"],
                    run["scenarios"],
                )
                await conn.executemany(
                    "insert into eval.results (run_id, scenario, scenario_version, repeat, status,"
                    " passed, checks, metrics, tool_calls, replies, store_requests, error)"
                    " values ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)",
                    [
                        (
                            run_id,
                            r["scenario"],
                            r["scenario_version"],
                            r["repeat"],
                            r["status"],
                            r["passed"],
                            r["checks"],
                            r["metrics"],
                            r["tool_calls"],
                            r["replies"],
                            r["store_requests"],
                            r["error"],
                        )
                        for r in run["results"]
                    ],
                )
        return run_id
    finally:
        if own_pool:
            await pool.close()


async def list_runs(pool: asyncpg.Pool, limit: int = 50) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "select id, agent, model, mode, repeats, git_sha, started_at, finished_at, summary"
            " from eval.runs order by id desc limit $1",
            limit,
        )
    return [dict(r) for r in rows]


async def get_run(pool: asyncpg.Pool, run_id: int) -> dict | None:
    async with pool.acquire() as conn:
        run = await conn.fetchrow("select * from eval.runs where id = $1", run_id)
        if run is None:
            return None
        results = await conn.fetch(
            "select scenario, scenario_version, repeat, status, passed, checks, metrics,"
            " tool_calls, replies, store_requests, error"
            " from eval.results where run_id = $1 order by scenario, repeat",
            run_id,
        )
    run = dict(run)
    run["results"] = [dict(r) for r in results]
    for r in run["results"]:
        r["key"] = f"{r['scenario']}@v{r['scenario_version']}"
    return run
