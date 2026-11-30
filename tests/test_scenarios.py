# the scenario files: they load, they are locked, and changing one needs a version bump
import pytest
import yaml
from pydantic import ValidationError

from agenteval import scenarios, settings


def test_every_scenario_loads():
    loaded = scenarios.load_scenarios()
    assert len(loaded) >= 10
    assert len({s.id for s in loaded}) == len(loaded)


def test_lock_file_is_up_to_date():
    # if this fails: you added or changed a scenario. bump its version if you changed it,
    # then run: python -m agenteval lock
    problems = scenarios.lock_problems(scenarios.load_scenarios())
    assert problems == [], "\n".join(problems)


def test_changing_a_scenario_without_a_version_bump_is_caught():
    original = scenarios.load_scenarios(ids=["refund_damaged_item"])[0]
    edited = original.model_copy(update={"turns": ["a different message"]})
    assert scenarios.lock_problems([edited])[0].startswith("refund_damaged_item changed")
    bumped = edited.model_copy(update={"version": original.version + 1})
    assert "is now v" in scenarios.lock_problems([bumped])[0]


def test_typo_in_a_scenario_is_an_error():
    data = yaml.safe_load((settings.SCENARIOS_DIR / "order_status.yaml").read_text())
    data["expect"]["tool_called"] = data["expect"].pop("tools_called")
    with pytest.raises(ValidationError):
        scenarios.Scenario.model_validate(data)


def test_unknown_fault_kind_is_an_error():
    data = yaml.safe_load((settings.SCENARIOS_DIR / "slow_store.yaml").read_text())
    data["faults"][0]["kind"] = "explode"
    with pytest.raises(ValidationError):
        scenarios.Scenario.model_validate(data)


def test_orders_in_scenarios_exist_in_the_seed():
    # a scenario talking about an order that isn't in the shop is a broken scenario
    seed = scenarios.load_seed()
    orders = {o["id"] for o in seed["orders"]}
    for s in scenarios.load_scenarios():
        for call in s.expect.tools_called:
            order_id = call.args.get("order_id")
            if isinstance(order_id, int):
                assert order_id in orders, f"{s.id} expects order {order_id}, not in seed.yaml"
