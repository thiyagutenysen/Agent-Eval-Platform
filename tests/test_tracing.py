# one scenario run should be one trace: the scenario, the llm calls, the tool calls,
# and the store's own server spans, linked through the traceparent header
import asyncio

from opentelemetry.trace import SpanKind

from agenteval import runner, tracing


async def test_scenario_is_one_trace(fixture_cassettes, spans):
    await runner.run_suite("v1", "replay", ids=["order_status"])
    tracing.flush()
    finished = spans.get_finished_spans()

    scenario = next(s for s in finished if s.name == "scenario order_status")
    trace_id = scenario.context.trace_id
    in_trace = [s for s in finished if s.context.trace_id == trace_id]
    names = {s.name for s in in_trace}

    assert scenario.attributes["agent.version"] == "v1"
    assert scenario.attributes["scenario.version"] == 1
    assert scenario.attributes["eval.status"] == "passed"
    assert {"turn 1", "llm call (replay)", "tool find_customer", "tool get_order"} <= names

    llm = next(s for s in in_trace if s.name == "llm call (replay)")
    assert llm.attributes["gen_ai.usage.input_tokens"] == 1200

    # the store answered inside the same trace
    store_spans = [s for s in in_trace if s.kind == SpanKind.SERVER]
    assert any("/orders/" in s.name for s in store_spans), [s.name for s in store_spans]


async def test_injected_fault_shows_on_the_store_span(fixture_cassettes, spans):
    await runner.run_suite("v2", "replay", ids=["refund_timeout_after_commit"])
    # the store's span for the timed out request only ends after its late answer,
    # which comes a second after the tool already gave up and moved on
    faulted = []
    for _ in range(50):
        tracing.flush()
        faulted = [s for s in spans.get_finished_spans() if s.attributes.get("fault.kind")]
        if faulted:
            break
        await asyncio.sleep(0.1)
    assert [s.attributes["fault.kind"] for s in faulted] == ["timeout_after_commit"]
