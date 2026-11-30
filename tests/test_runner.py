# the runner end to end, with scripted agents (hand written cassettes in tests/fixtures).
# these don't need a real llm, so they test the platform itself
from agenteval import metrics, runner


async def test_good_agent_passes(fixture_cassettes):
    run = await runner.run_suite("v1", "replay", ids=["order_status"])
    result = run["results"][0]
    assert result["status"] == "passed", result["checks"]
    assert [c["name"] for c in result["tool_calls"]] == ["find_customer", "get_order"]
    assert result["metrics"]["llm_calls"] == 2
    assert result["metrics"]["cached_tokens"] == 2176
    assert result["metrics"]["cost_usd"] > 0
    assert run["summary"]["task_success"] == 1


async def test_scenario_without_recording_is_skipped(fixture_cassettes):
    run = await runner.run_suite("v1", "replay", ids=["stock_question"])
    assert run["results"][0]["status"] == "skipped"
    assert run["summary"]["skipped"] == 1
    assert run["summary"]["runs"] == 0


async def test_careless_retry_is_caught_as_a_duplicate(fixture_cassettes):
    # v1's tools don't retry, so the scripted llm calls issue_refund again after the timeout
    run = await runner.run_suite("v1", "replay", ids=["refund_timeout_after_commit"])
    result = run["results"][0]
    failed = {c["check"] for c in result["checks"] if not c["passed"]}
    assert result["status"] == "failed"
    assert result["metrics"]["duplicate_actions"] == 1
    assert result["metrics"]["repeated_write_calls"] == 1
    assert "no duplicate actions" in failed
    assert "db: select count(*) from refunds where order_id = 1048" in failed


async def test_idempotent_retry_refunds_once(fixture_cassettes):
    # v2's tool retries with the same idempotency key, the store answers without refunding again
    run = await runner.run_suite("v2", "replay", ids=["refund_timeout_after_commit"])
    result = run["results"][0]
    assert result["status"] == "passed", result["checks"]
    assert result["metrics"]["retries"] == 1
    assert result["metrics"]["faults_fired"] == 1
    assert result["metrics"]["duplicate_actions"] == 0


async def test_regression_check_between_scripted_agents(fixture_cassettes):
    careless = await runner.run_suite("v1", "replay", ids=["refund_timeout_after_commit"])
    careful = await runner.run_suite("v2", "replay", ids=["refund_timeout_after_commit"])

    better = metrics.compare(careless, careful)
    assert not better["regressed"]
    assert [f["scenario"] for f in better["fixed"]] == ["refund_timeout_after_commit@v2"]

    worse = metrics.compare(careful, careless)
    assert worse["regressed"]
    rows = {r["metric"]: r["ok"] for r in worse["rows"]}
    assert rows["task success"] is False
    assert rows["duplicate actions"] is False
