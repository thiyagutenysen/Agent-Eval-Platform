# shared test setup
# a real store server on a free port (in a thread), postgres from DATABASE_URL,
# and an in-memory span exporter so the tracing tests can look at spans
import socket
import threading
import time

import pytest
import uvicorn
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from agenteval import scenarios, settings, store_db, tracing

FIXTURES = settings.ROOT / "tests" / "fixtures"

# set up tracing before anything else asks for the global tracer provider
SPANS = InMemorySpanExporter()
tracing.setup_tracing("agenteval-tests", extra_exporter=SPANS)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session", autouse=True)
def store_url():
    port = free_port()
    config = uvicorn.Config("agenteval.store:app", host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    # wait till it answers
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    else:
        raise RuntimeError("store server did not start")

    url = f"http://127.0.0.1:{port}"
    old_url = settings.STORE_URL
    settings.STORE_URL = url
    yield url
    settings.STORE_URL = old_url
    server.should_exit = True
    thread.join(timeout=10)


@pytest.fixture
def spans():
    SPANS.clear()
    return SPANS


@pytest.fixture
async def pool():
    pool = await store_db.create_pool(2)
    yield pool
    await pool.close()


@pytest.fixture
async def make_run(pool):
    # a fresh copy of the shop, optionally with faults, dropped after the test
    made = []

    async def make(faults=None):
        schema = store_db.new_run_schema()
        await store_db.create_run_schema(pool, schema, scenarios.load_seed(), faults or [])
        made.append(schema)
        return schema

    yield make
    for schema in made:
        await store_db.drop_run_schema(pool, schema)


@pytest.fixture
def fixture_cassettes(monkeypatch):
    # hand written recordings of scripted agents, so platform tests don't depend on a real llm
    monkeypatch.setattr(settings, "CASSETTES_DIR", FIXTURES / "cassettes")
