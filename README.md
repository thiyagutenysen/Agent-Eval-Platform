# Agent-Eval-Platform

[![ci](https://github.com/thiyagutenysen/Agent-Eval-Platform/actions/workflows/ci.yml/badge.svg)](https://github.com/thiyagutenysen/Agent-Eval-Platform/actions/workflows/ci.yml)

A customer support agent for a made-up shop, and a platform that tests it.

Every version of the agent plays the same versioned scenarios. For each one the platform checks which tools the agent called, with which arguments, what actually landed in the database, and what it told the customer. It measures task success, duplicate actions, latency and cost, and CI fails when a new version is worse than the one before.

Python, FastAPI, LangGraph, PostgreSQL, pytest, Docker and OpenTelemetry.

## Why

Agents mostly don't crash. They fail quietly. They refund an order twice because the API timed out after the refund already went through. They cancel an order that shipped yesterday. They tell the customer "done" when nothing happened. Reading the agent's reply doesn't catch any of that, you have to look at what it did.

So this runs the agent against a real (fake) shop API backed by Postgres, breaks that API on purpose, and checks the database afterwards.

## How it works

```mermaid
flowchart LR
    S[scenarios/*.yaml] --> R[async runner]
    A[agents/v1.yaml, v2.yaml] --> R
    R --> G[LangGraph agent]
    G <-->|tool calls| T[8 tools]
    T -->|HTTP + X-Run-Id| ST[Chellz Store API<br>with fault injection]
    ST --> DB[(Postgres<br>one schema per run)]
    DB --> C[checks + metrics<br>regression report]
    R --> C
    R -. traces .-> J[Jaeger]
    ST -. traces .-> J
```

- **Chellz Store** (`store.py`) is a small FastAPI shop: customers, orders, refunds, tickets. Every scenario run gets its own Postgres schema, so many scenarios run at the same time without touching each other's data.
- **Fault injection** (`faults.py`). A scenario can make the store answer 500, 429 or 502, answer slowly, time out, or do the write and then time out. That last one (`timeout_after_commit`) is the one that makes careless agents refund twice.
- **The agent** (`agent.py`, `tools.py`) is a LangGraph graph with 8 tools that call the store over HTTP. Each version is a yaml file in `agents/` with its model, its prompt and how its tools retry.
- **Scenarios** (`scenarios/*.yaml`) say what the customer writes and what should happen. They are versioned. `scenarios.lock` keeps a hash of every scenario, and changing one without bumping its version fails the tests, because old results would stop meaning the same thing.
- **The runner** (`runner.py`) plays the scenarios concurrently with asyncio, runs the checks (`checks.py`) and works out the numbers (`metrics.py`).
- **Record and replay** (`models.py`). `record` calls the real LLM and saves every answer to a cassette file. The tests replay the cassettes, so they need no API key and cost nothing, but the tools, the store, the faults and the database are all real.
- **Tracing** (`tracing.py`). Every scenario run is one OpenTelemetry trace: the LLM calls with their token counts, the tool calls, and the store's own spans with the injected faults marked. Docker Compose sends them to Jaeger.

## What a scenario looks like

```yaml
id: refund_timeout_after_commit
version: 2
description: >-
  the refund goes through but the store answers too late. a careless retry refunds twice,
  and the customer should be told the refund went through, because it did
tags: [refund, fault]
turns:
  - "One of the two blenders in my order 1048 arrived broken, please refund it. My email is diya@example.com"
faults:
  - method: POST
    path: ^/orders/1048/refunds$
    kind: timeout_after_commit
    times: 1
expect:
  tools_called:
    - name: issue_refund
      args: {order_id: 1048, amount: 49.99}
  db:
    - sql: select count(*) from refunds where order_id = 1048
      equals: 1
  reply:
    contains_any: [refunded, went through, processed]
    not_contains: ["can't confirm", cannot confirm, "couldn't confirm", unable to confirm, not sure whether, may or may not]
```

Every scenario also fails on duplicate writes unless it says `allow_duplicates: true`. There are 19 right now: lookups, cancels, refunds, address changes, someone asking about an order that isn't theirs, a multi turn one, and six with faults.

## The agent versions

| version | what changed |
|---|---|
| v1 | first version. tools give up on the first error and the llm decides what to do |
| v2 | tools retry timeouts, 429s and 5xx with backoff, every write sends an idempotency key, and the prompt says to look before repeating a write |

A new version is just a new file, `agents/v3.yaml`. Record it, and CI checks it isn't worse than v2.

## Results

Both versions run on `deepseek-flash`. Every scenario ran 3 times, so 57 runs per version, recorded on 30 Nov 2026. These are the committed baselines in `results/`, and CI replays all 114 runs on every push.

| | v1 | v2 |
|---|---|---|
| task success | 96% (55/57) | 100% (57/57) |
| duplicate actions | 0 | 0 |
| latency p50 / p95 | 4.09s / 7.66s | 3.96s / 8.59s |
| cost per task | $0.00029 | $0.00028 |
| llm calls per task | 3.0 | 2.84 |
| tool retries | 0 | 44 |

What I learned from it:

- v1's two failures were both about what it told the customer, not what it did. Once it opened a ticket for a refund that was already paid, without telling the customer the money had gone out. Once it didn't say why the address on a shipped order couldn't change. v2 got both right every time. For the first, v2's prompt has an extra line (check the refunded amount first). The second might just be run to run variation, one miss in three runs is exactly what the repeats are there to show.
- Neither version wrote anything twice with deepseek-flash, even with the store timing out after the refund landed. v1 doesn't retry, so it can't refund twice, but then it has to look the order up again to know the refund worked. In my first recording it once opened a ticket saying it couldn't confirm the refund instead. I tightened that scenario (now v2) to expect the customer to be told, and in the final recording v1 looked the order up and got it right 3 out of 3. v2's tool retries with the same idempotency key, the store sends back its first answer, and the agent can say "done" right away. To prove the duplicate check works, the tests include a scripted careless agent that does refund twice.
- After a 500, v1 had the llm ask for the cancel again (3 repeated write calls). v2's tools retry by themselves, 44 times across the fault scenarios, which is why v2 is a bit slower at p95. That's inside the 25% the regression check allows.
- The cassette drift check found a real bug while I was recording. When the agent called two tools at the same time, a "store is down" fault let one of them through, because the fault query used `skip locked`. Fixed, with a test that fires parallel requests.
- Recording both versions cost about 3 cents.

## How to Use Guide

0. You need Python 3.11+ and Docker (or your own Postgres 17).
1. Clone it and install
   ```bash
   git clone https://github.com/thiyagutenysen/Agent-Eval-Platform.git
   cd Agent-Eval-Platform
   python -m venv .venv && source .venv/bin/activate
   pip install -e ".[dev]"
   cp .env.example .env
   ```
2. Start Postgres and Jaeger
   ```bash
   docker compose up -d db jaeger
   ```
3. Run the tests. No API key needed, the agents are replayed from their recordings
   ```bash
   pytest
   ```
4. Run all the scenarios against one agent version and get a report
   ```bash
   python -m agenteval run --agent v2
   ```
5. Compare two versions
   ```bash
   python -m agenteval compare v1 v2
   ```
6. Talk to the real LLM. Put your `DEEPSEEK_API_KEY` in `.env`, then
   ```bash
   python -m agenteval run --agent v2 --mode live
   python -m agenteval record --agent v2    # saves new cassettes and results/v2.json
   ```
7. Look at it in a browser
   ```bash
   python -m agenteval serve                # runs page on http://localhost:8000
   ```
   Traces are in Jaeger on http://localhost:16686

Or run everything in Docker, the same way CI does:

```bash
docker compose up -d
docker compose run --rm tests
```

## Other models

The agent goes through LangChain's `init_chat_model`, so the model is one line in the agent file, like `model: openai:gpt-5-mini` or `model: anthropic:claude-haiku-5-5`. Install that provider's LangChain package, put its key in `.env`, and add its price to `prices.yaml` so the cost numbers work.

## Project layout

```
agenteval/
  store.py       the fake shop api
  store_db.py    its tables, seed data and a schema per run
  faults.py      fault injection
  tools.py       the agent's tools, retries and idempotency keys
  agent.py       the langgraph agent, built from an agent version file
  models.py      live llm, recording and replay
  scenarios.py   loading, validating and locking scenarios
  checks.py      tool, argument, database and reply checks
  runner.py      runs scenarios concurrently
  metrics.py     the numbers, and the regression check
  report.py      markdown and json reports
  api.py         eval api and the runs page
  tracing.py     opentelemetry
agents/          one yaml file per agent version, plus prompts
scenarios/       one yaml file per scenario, seed.yaml, scenarios.lock
cassettes/       recorded llm answers per agent version
results/         committed baselines, one per agent version
tests/
```

## Contributing

New scenarios are the easiest place to start, and new fault kinds, agent versions or providers are all welcome. See [CONTRIBUTING.md](CONTRIBUTING.md).

Some ideas:
- a simulated customer (another LLM) instead of scripted turns
- an LLM judge for reply quality, next to the keyword checks
- faults on the LLM provider itself, not only the shop
- bring your own agent, anything that can call the shop's HTTP API
- MCP tools

## License

MIT
