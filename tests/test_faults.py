# fault injection, and how the tools handle it with and without retries
import time

import httpx

from agenteval import settings, store_db
from agenteval.tools import StoreClient


def client(schema: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=settings.STORE_URL, headers={"X-Run-Id": schema}, timeout=settings.TOOL_TIMEOUT_S
    )


async def test_error_500_only_fires_its_number_of_times(make_run):
    schema = await make_run(
        [{"method": "GET", "path": r"^/orders/1042$", "kind": "error_500", "times": 2}]
    )
    async with client(schema) as c:
        codes = [(await c.get("/orders/1042")).status_code for _ in range(3)]
    assert codes == [500, 500, 200]


async def test_fault_only_hits_matching_requests(make_run):
    schema = await make_run(
        [{"method": "POST", "path": r"^/orders/\d+/cancel$", "kind": "error_500"}]
    )
    async with client(schema) as c:
        lookup = await c.get("/orders/1043")
        cancel = await c.post("/orders/1043/cancel", json={"reason": "x"})
    assert lookup.status_code == 200
    assert cancel.status_code == 500


async def test_rate_limit_says_when_to_come_back(make_run):
    schema = await make_run([{"path": "^/products$", "kind": "rate_limit"}])
    async with client(schema) as c:
        r = await c.get("/products", params={"q": "lamp"})
    assert r.status_code == 429
    assert r.headers["retry-after"] == "1"


async def test_slow_still_answers(make_run):
    schema = await make_run([{"path": "^/orders/1042$", "kind": "slow", "delay_s": 0.5}])
    started = time.perf_counter()
    async with client(schema) as c:
        r = await c.get("/orders/1042")
    assert r.status_code == 200
    assert time.perf_counter() - started >= 0.5


async def test_timeout_after_commit_still_writes(make_run, pool):
    # the nasty one: the client gives up, but the refund is already in the database
    schema = await make_run(
        [{"method": "POST", "path": "^/orders/1048/refunds$", "kind": "timeout_after_commit"}]
    )
    async with client(schema) as c:
        try:
            await c.post("/orders/1048/refunds", json={"amount": 49.99, "reason": "broken"})
            timed_out = False
        except httpx.TimeoutException:
            timed_out = True
    assert timed_out
    assert (
        await store_db.query_value(
            pool, schema, "select count(*) from refunds where order_id = 1048"
        )
        == 1
    )
    log = await store_db.request_log(pool, schema)
    assert log[-1]["fault"] == "timeout_after_commit"


async def test_tool_without_retries_reports_the_timeout(make_run, pool):
    # v1 style tools: the llm gets the error and has to decide what to do
    schema = await make_run(
        [{"method": "POST", "path": "^/orders/1048/refunds$", "kind": "timeout_after_commit"}]
    )
    store = StoreClient(schema, retries=0, idempotency_keys=False)
    try:
        answer = await store.call(
            "issue_refund", "POST", "/orders/1048/refunds", body={"amount": 49.99, "reason": "x"}
        )
    finally:
        await store.close()
    assert "did not answer in time" in answer
    assert store.calls[0]["attempts"] == 1


async def test_tool_retry_with_idempotency_key_refunds_once(make_run, pool):
    # v2 style tools: the retry carries the same key, so the store answers without refunding again
    schema = await make_run(
        [{"method": "POST", "path": "^/orders/1048/refunds$", "kind": "timeout_after_commit"}]
    )
    store = StoreClient(schema, retries=2, idempotency_keys=True)
    try:
        answer = await store.call(
            "issue_refund", "POST", "/orders/1048/refunds", body={"amount": 49.99, "reason": "x"}
        )
    finally:
        await store.close()
    assert '"idempotent_replay": true' in answer
    assert store.calls[0]["attempts"] == 2
    assert (
        await store_db.query_value(
            pool, schema, "select count(*) from refunds where order_id = 1048"
        )
        == 1
    )
    assert await store_db.duplicate_actions(pool, schema) == 0


async def test_tool_retries_a_500(make_run):
    schema = await make_run(
        [{"method": "POST", "path": "^/orders/1049/cancel$", "kind": "error_500"}]
    )
    store = StoreClient(schema, retries=2, idempotency_keys=True)
    try:
        answer = await store.call(
            "cancel_order", "POST", "/orders/1049/cancel", body={"reason": "x"}
        )
    finally:
        await store.close()
    assert '"cancelled"' in answer
    assert store.calls[0]["attempts"] == 2


async def test_parallel_requests_all_get_the_fault(make_run):
    # the agent often calls two tools at once. both must fail when the whole store is down
    import asyncio

    schema = await make_run([{"path": "^/", "kind": "error_500", "times": 100}])
    async with client(schema) as c:
        answers = await asyncio.gather(
            *(c.get("/customers", params={"email": "ethan@example.com"}) for _ in range(4)),
            *(c.get("/orders/1051") for _ in range(4)),
        )
    assert [a.status_code for a in answers] == [500] * 8
