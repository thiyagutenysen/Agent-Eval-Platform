# every recorded agent version, replayed from its cassettes, must still match its committed
# baseline in results/. this is what catches a code change that breaks an agent that worked,
# and the last test stops a new agent version that is worse than the one before it
import asyncio

import pytest

from agenteval import agent as agents
from agenteval import metrics, report, runner

RECORDED = [name for name in agents.list_agents() if report.load_baseline(name)]
CASES = [(name, key) for name in RECORDED for key in report.load_baseline(name)["scenarios"]]


@pytest.fixture(scope="module")
def replays():
    # every scenario of every recorded version, all at the same time
    async def go():
        runs = await asyncio.gather(*(runner.run_suite(name, "replay") for name in RECORDED))
        return dict(zip(RECORDED, runs, strict=True))

    return asyncio.run(go())


@pytest.mark.skipif(not RECORDED, reason="no recorded agent versions yet")
@pytest.mark.parametrize("agent_name, key", CASES)
def test_replay_matches_the_recording(replays, agent_name, key):
    recorded = report.load_baseline(agent_name)["scenarios"][key]
    replayed = replays[agent_name]["scenarios"].get(key)
    assert replayed is not None, f"{key} didn't run, is its cassette missing?"
    assert replayed["pass_rate"] == recorded["pass_rate"], replayed["failed_checks"]
    assert replayed["duplicate_actions"] == recorded["duplicate_actions"]


@pytest.mark.skipif(not RECORDED, reason="no recorded agent versions yet")
@pytest.mark.parametrize("agent_name", RECORDED)
def test_no_regression_against_the_baseline(replays, agent_name):
    compared = metrics.compare(report.load_baseline(agent_name), replays[agent_name])
    assert not compared["regressed"], report.compare_markdown(compared)


@pytest.mark.skipif(not RECORDED, reason="no recorded agent versions yet")
@pytest.mark.parametrize("agent_name", RECORDED)
def test_cassettes_have_not_drifted(replays, agent_name):
    # the code now asks the llm something different from when it was recorded,
    # so the canned answers don't fit any more: record again with a real key
    drift = replays[agent_name]["summary"]["cassette_drift"]
    assert (
        drift == 0
    ), f"{drift} llm calls drifted, run: python -m agenteval record --agent {agent_name}"


def test_newest_version_is_not_worse_than_the_one_before():
    if len(RECORDED) < 2:
        pytest.skip("need two recorded agent versions")
    before, newest = RECORDED[-2], RECORDED[-1]
    compared = metrics.compare(report.load_baseline(before), report.load_baseline(newest))
    assert not compared["regressed"], report.compare_markdown(compared)
