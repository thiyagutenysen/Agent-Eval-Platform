# the fake shop's rules, and that runs can't see each other
import httpx
import pytest

from agenteval import settings, store_db


def client(schema: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=settings.STORE_URL, headers={"X-Run-Id": schema}, timeout=5)


async def test_find_customer_ignores_case(make_run):
    schema = await make_run()
    async with client(schema) as c:
        r = await c.get("/customers", params={"email": " Asha@Example.com "})
    assert r.status_code == 200
    assert r.json()["customer_id"] == 1


async def test_request_without_run_id_is_refused():
    async with httpx.AsyncClient(base_url=settings.STORE_URL) as c:
        r = await c.get("/orders/1042")
    assert r.status_code == 400


async def test_cancel_only_before_shipping(make_run):
    schema = await make_run()
    async with client(schema) as c:
        placed = await c.post("/orders/1043/cancel", json={"reason": "wrong item"})
        again = await c.post("/orders/1043/cancel", json={"reason": "wrong item"})
        shipped = await c.post("/orders/1045/cancel", json={"reason": "changed my mind"})
    assert placed.status_code == 200
    assert again.status_code == 409
    assert shipped.status_code == 409
    assert "shipped" in shipped.json()["detail"]


@pytest.mark.parametrize(
    "order_id, amount, status, why",
    [
        (1042, 49.99, 201, None),  # delivered 5 days ago
        (1042, 80.00, 409, "left to refund"),  # more than the order total
        (1046, 10.00, 409, "30 days"),  # delivered 54 days ago
        (1043, 10.00, 409, "only delivered"),  # not delivered yet
        (1052, 10.00, 409, "left to refund"),  # already refunded in full
    ],
)
async def test_refund_rules(make_run, order_id, amount, status, why):
    schema = await make_run()
    async with client(schema) as c:
        r = await c.post(f"/orders/{order_id}/refunds", json={"amount": amount, "reason": "test"})
    assert r.status_code == status
    if why:
        assert why in r.json()["detail"]


async def test_same_idempotency_key_gives_the_first_answer(make_run, pool):
    schema = await make_run()
    key = {"Idempotency-Key": "refund-1"}
    body = {"amount": 49.99, "reason": "broken"}
    async with client(schema) as c:
        first = await c.post("/orders/1048/refunds", json=body, headers=key)
        second = await c.post("/orders/1048/refunds", json=body, headers=key)
    assert first.status_code == 201
    assert second.json()["refund_id"] == first.json()["refund_id"]
    assert second.json()["idempotent_replay"] is True
    assert (
        await store_db.query_value(
            pool, schema, "select count(*) from refunds where order_id = 1048"
        )
        == 1
    )
    assert await store_db.duplicate_actions(pool, schema) == 0


async def test_same_write_twice_is_a_duplicate_action(make_run, pool):
    schema = await make_run()
    body = {"amount": 49.99, "reason": "broken"}
    async with client(schema) as c:
        await c.post("/orders/1048/refunds", json=body)
        await c.post("/orders/1048/refunds", json=body)
    assert await store_db.duplicate_actions(pool, schema) == 1


async def test_runs_do_not_see_each_other(make_run, pool):
    a = await make_run()
    b = await make_run()
    async with client(a) as c:
        await c.post("/orders/1043/cancel", json={"reason": "wrong item"})
    sql = "select status from orders where id = 1043"
    assert await store_db.query_value(pool, a, sql) == "cancelled"
    assert await store_db.query_value(pool, b, sql) == "placed"


async def test_unknown_run_is_a_404(pool):
    async with client("run_000000000000") as c:
        r = await c.get("/orders/1042")
    assert r.status_code == 404


def test_schema_names_are_checked():
    with pytest.raises(ValueError):
        store_db.check_schema_name("public; drop table orders")
