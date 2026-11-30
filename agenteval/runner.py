# async runner: plays the scenarios against one agent version, several at the same time.
# for every scenario run:
#   1. fresh copy of the shop in its own postgres schema, with that scenario's faults
#   2. the customer's messages go to the agent one turn at a time
#   3. checks on tool calls, arguments, db rows and replies, plus latency, tokens and cost
import asyncio
import json
import logging
import subprocess
import time
from collections import Counter
from datetime import UTC, datetime

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.errors import GraphRecursionError

from agenteval import agent as agents
from agenteval import checks, metrics, models, report, settings, store_db, tracing
from agenteval import scenarios as scenario_files
from agenteval.tools import WRITE_TOOLS, StoreClient, make_tools

logger = logging.getLogger(__name__)


def text_of(message) -> str:
    content = message.content
    if isinstance(content, list):
        # some providers answer with a list of blocks
        content = " ".join(b.get("text", "") for b in content if isinstance(b, dict))
    return content or ""


def tool_calls_of(messages: list) -> list[dict]:
    # pair every tool call the llm asked for with the answer it got back
    answers = {m.tool_call_id: text_of(m) for m in messages if isinstance(m, ToolMessage)}
    calls = []
    for m in messages:
        if isinstance(m, AIMessage):
            for c in m.tool_calls:
                calls.append({"name": c["name"], "args": c["args"], "result": answers.get(c["id"])})
    return calls


def repeated_writes(tool_calls: list[dict]) -> int:
    # the llm asking for the exact same write twice
    seen = Counter(
        json.dumps([c["name"], c["args"]], sort_keys=True)
        for c in tool_calls
        if c["name"] in WRITE_TOOLS
    )
    return sum(n - 1 for n in seen.values() if n > 1)


def git_sha() -> str | None:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=settings.ROOT,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return out.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


async def run_scenario(scenario, version, mode, repeat, pool, base_seed, prices) -> dict:
    schema = store_db.new_run_schema()
    seed = store_db.merge_seed(base_seed, scenario.seed_extra, scenario.today)
    cassette = models.cassette_path(version["name"], scenario.id, scenario.version, repeat)
    result = {
        "scenario": scenario.id,
        "scenario_version": scenario.version,
        "key": scenario.key,
        "repeat": repeat,
        "agent": version["name"],
        "mode": mode,
        "status": "error",
        "passed": False,
        "checks": [],
        "metrics": {},
        "tool_calls": [],
        "replies": [],
        "store_requests": [],
        "error": None,
    }
    store = None
    model = None

    with tracing.tracer.start_as_current_span(f"scenario {scenario.id}") as span:
        span.set_attribute("agent.version", version["name"])
        span.set_attribute("scenario.id", scenario.id)
        span.set_attribute("scenario.version", scenario.version)
        span.set_attribute("eval.mode", mode)
        span.set_attribute("eval.repeat", repeat)
        try:
            await store_db.create_run_schema(
                pool, schema, seed, [f.model_dump() for f in scenario.faults]
            )
            store = StoreClient(schema, version["tool_retries"], version["idempotency_keys"])
            tools = make_tools(store)
            model = models.make_model(mode, version, tools, cassette)
            graph = agents.build_agent(version, model, tools, str(seed["today"]))

            # the conversation, one customer message per turn
            started = time.perf_counter()
            messages = []
            limit = {"recursion_limit": version["max_steps"] * 2 + 1}
            for number, text in enumerate(scenario.turns, 1):
                with tracing.tracer.start_as_current_span(f"turn {number}"):
                    messages.append(HumanMessage(text))
                    state = await graph.ainvoke({"messages": messages}, limit)
                    messages = state["messages"]
                    result["replies"].append(text_of(messages[-1]))
            wall = time.perf_counter() - started

            # what happened, from the agent's side and from the store's side
            result["tool_calls"] = tool_calls_of(messages)
            result["store_requests"] = await store_db.request_log(pool, schema)
            result["metrics"] = await scenario_metrics(
                result, model, store, wall, mode, pool, schema, prices
            )

            # the checks
            expect = scenario.expect
            result["checks"] = (
                checks.check_tools(expect, result["tool_calls"])
                + await checks.check_db(expect, pool, schema)
                + checks.check_reply(expect, result["replies"])
                + checks.check_limits(expect, result["metrics"])
            )
            result["passed"] = all(c["passed"] for c in result["checks"])
            result["status"] = "passed" if result["passed"] else "failed"
        except models.CassetteMissing as e:
            result["status"] = "skipped"
            result["error"] = str(e)
        except GraphRecursionError:
            result["error"] = (
                f"agent went past max_steps ({version['max_steps']}) without answering"
            )
        except Exception as e:
            logger.exception("%s crashed", scenario.key)
            result["error"] = f"{e.__class__.__name__}: {e}"
        finally:
            if store is not None:
                await store.close()
            if not settings.KEEP_RUN_SCHEMAS:
                await store_db.drop_run_schema(pool, schema)

        # save the recording even when the agent failed or looped, so a replay fails the same way
        if mode == "record" and model is not None and model.recorded:
            model.save_cassette(
                {
                    "agent": version["name"],
                    "scenario": scenario.id,
                    "scenario_version": scenario.version,
                    "repeat": repeat,
                }
            )

        if result["error"] and result["status"] == "error":
            result["checks"].append(
                {"check": "ran without errors", "passed": False, "detail": result["error"]}
            )
        span.set_attribute("eval.status", result["status"])
        for name in ("latency_s", "cost_usd", "duplicate_actions", "llm_calls"):
            if name in result["metrics"]:
                span.set_attribute(f"eval.{name}", result["metrics"][name])
    return result


async def scenario_metrics(result, model, store, wall, mode, pool, schema, prices) -> dict:
    llm_s = sum(c["took_s"] for c in model.calls)
    tokens = {
        key: sum(c[key] for c in model.calls)
        for key in ("input_tokens", "output_tokens", "cached_tokens")
    }
    cost = sum(models.cost_usd(model.model_name, c, prices) for c in model.calls)
    return {
        # in replay the llm answers instantly, so add back how long it took when recorded
        "latency_s": round(wall + llm_s if mode == "replay" else wall, 3),
        "llm_s": round(llm_s, 3),
        "tool_s": round(sum(c["took_s"] for c in store.calls), 3),
        "llm_calls": len(model.calls),
        "tool_calls": len(result["tool_calls"]),
        "store_requests": len(result["store_requests"]),
        "retries": sum(c["attempts"] - 1 for c in store.calls),
        "faults_fired": sum(1 for r in result["store_requests"] if r["fault"]),
        **tokens,
        "cost_usd": round(cost, 6),
        "duplicate_actions": await store_db.duplicate_actions(pool, schema),
        "repeated_write_calls": repeated_writes(result["tool_calls"]),
        "cassette_drift": getattr(model, "drift", 0),
    }


async def run_suite(
    agent_name: str,
    mode: str = "replay",
    ids: list[str] | None = None,
    tags: list[str] | None = None,
    repeats: int | None = None,
    concurrency: int = settings.CONCURRENCY,
) -> dict:
    # a replay plays every recorded repeat, so it lines up with the baseline
    if repeats is None:
        baseline = report.load_baseline(agent_name) if mode == "replay" else None
        repeats = baseline["repeats"] if baseline else 1
    version = agents.load_agent(agent_name)
    chosen = scenario_files.load_scenarios(ids, tags)
    base_seed = scenario_files.load_seed()
    prices = models.load_prices()
    started_at = datetime.now(UTC)
    print(f"running {len(chosen)} scenarios x{repeats} against agent {agent_name} ({mode})")
    logger.info("run started: agent=%s mode=%s scenarios=%d", agent_name, mode, len(chosen))

    pool = await store_db.create_pool()
    gate = asyncio.Semaphore(concurrency)

    async def one(scenario, repeat):
        async with gate:
            result = await run_scenario(scenario, version, mode, repeat, pool, base_seed, prices)
        failed = [c["check"] for c in result["checks"] if not c["passed"]]
        print(f"  {result['status']:<7} {result['key']} #{repeat}  {'; '.join(failed)}")
        return result

    try:
        with tracing.tracer.start_as_current_span(f"eval run {agent_name}"):
            results = await asyncio.gather(*(one(s, r) for s in chosen for r in range(repeats)))
    finally:
        await pool.close()
        tracing.flush()

    run = {
        "agent": agent_name,
        "model": version["model"],
        "mode": mode,
        "repeats": repeats,
        "git_sha": git_sha(),
        "started_at": started_at.isoformat(timespec="seconds"),
        "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
        **metrics.summarize(results),
        "results": results,
    }
    logger.info("run finished: %s", json.dumps(run["summary"]))
    return run
