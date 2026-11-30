# the eval api and its page
import asyncio
import time

from fastapi.testclient import TestClient

from agenteval import api, store_db


def delete_run(run_id: int):
    async def go():
        pool = await store_db.create_pool(1)
        async with pool.acquire() as conn:
            await conn.execute("delete from eval.runs where id = $1", run_id)
        await pool.close()

    asyncio.run(go())


def test_lists_and_page():
    with TestClient(api.app) as client:
        agents = client.get("/agents").json()
        assert {"v1", "v2"} <= {a["agent"] for a in agents}
        assert len(client.get("/scenarios").json()) >= 10
        assert client.post("/runs", json={"agent": "v99"}).status_code == 404
        page = client.get("/")
        assert page.status_code == 200
        assert "Agent versions" in page.text


def test_run_job_end_to_end(fixture_cassettes):
    with TestClient(api.app) as client:
        job = client.post("/runs", json={"agent": "v1", "scenarios": ["order_status"]}).json()
        for _ in range(150):
            job = client.get(f"/jobs/{job['id']}").json()
            if job["status"] != "running":
                break
            time.sleep(0.2)
        assert job["status"] == "done", job

        try:
            run = client.get(f"/runs/{job['run_id']}").json()
            assert run["summary"]["task_success"] == 1
            assert run["results"][0]["key"] == "order_status@v1"
            assert client.get(f"/runs/{job['run_id']}/view").status_code == 200
            same = client.get(f"/compare/{job['run_id']}/{job['run_id']}").json()
            assert same["regressed"] is False
        finally:
            delete_run(job["run_id"])
