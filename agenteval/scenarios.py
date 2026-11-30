# versioned test scenarios
# one yaml file per scenario in scenarios/. a scenario has a version number, and
# scenarios.lock remembers a hash of each version. if a scenario's content changes without a
# version bump the tests fail, because old results would no longer mean the same thing
import hashlib
import json
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from agenteval import settings
from agenteval.faults import FAULT_KINDS

LOCK_FILE = "scenarios.lock"
SEED_FILE = "seed.yaml"


class Strict(BaseModel):
    # unknown keys are an error, so a typo like "tool_called" doesn't silently check nothing
    model_config = ConfigDict(extra="forbid")


class ToolExpectation(Strict):
    name: str
    # plain values must match (numbers within 0.01, text ignoring case), or use an operator:
    # {contains: x}, {one_of: [a, b]}, {approx: 1.5}, {gte: 1}, {lte: 9},
    # {regex: "..."}, {any: true}
    args: dict[str, Any] = {}


class DbCheck(Strict):
    # runs inside the run's own schema, the first column of the first row is compared
    sql: str
    equals: Any = None
    at_least: float | None = None
    at_most: float | None = None


class ReplyCheck(Strict):
    # contains_* look at the agent's last reply, not_contains looks at every reply
    contains_any: list[str] = []
    contains_all: list[str] = []
    not_contains: list[str] = []


class Limits(Strict):
    max_latency_s: float | None = None
    max_cost_usd: float | None = None
    max_llm_calls: int | None = None


class Expect(Strict):
    tools_called: list[ToolExpectation] = []
    tools_not_called: list[str] = []
    max_calls: dict[str, int] = {}
    db: list[DbCheck] = []
    reply: ReplyCheck = ReplyCheck()
    limits: Limits = Limits()
    # duplicate writes fail every scenario unless it says they are fine
    allow_duplicates: bool = False


class Fault(Strict):
    method: str = "*"
    path: str  # regex on the request path, like "^/orders/1048/refunds$"
    kind: Literal[tuple(sorted(FAULT_KINDS))]
    times: int = Field(default=1, ge=1)
    delay_s: float = 0


class Scenario(Strict):
    id: str = Field(pattern=r"^[a-z0-9_]+$")
    version: int = Field(ge=1)
    description: str
    tags: list[str] = []
    # what the customer says, one message per turn
    turns: list[str] = Field(min_length=1)
    # the shop's date, defaults to the one in seed.yaml
    today: str | None = None
    # rows this scenario adds to the shared shop data in seed.yaml
    seed_extra: dict[str, list[dict]] = {}
    faults: list[Fault] = []
    expect: Expect

    @property
    def key(self) -> str:
        return f"{self.id}@v{self.version}"


def scenario_hash(scenario: Scenario) -> str:
    text = json.dumps(scenario.model_dump(mode="json"), sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def scenario_files():
    return sorted(
        p for p in settings.SCENARIOS_DIR.glob("*.yaml") if p.name not in (SEED_FILE, LOCK_FILE)
    )


def load_scenarios(ids: list[str] | None = None, tags: list[str] | None = None) -> list[Scenario]:
    scenarios = []
    for path in scenario_files():
        scenario = Scenario.model_validate(yaml.safe_load(path.read_text()))
        if scenario.id != path.stem:
            raise ValueError(f"{path.name}: id is {scenario.id!r}, it should match the file name")
        scenarios.append(scenario)
    if ids:
        missing = set(ids) - {s.id for s in scenarios}
        if missing:
            raise ValueError(f"no scenario called {', '.join(sorted(missing))}")
        scenarios = [s for s in scenarios if s.id in ids]
    if tags:
        scenarios = [s for s in scenarios if set(tags) & set(s.tags)]
    return scenarios


def load_seed() -> dict:
    return yaml.safe_load((settings.SCENARIOS_DIR / SEED_FILE).read_text())


def read_lock() -> dict:
    path = settings.SCENARIOS_DIR / LOCK_FILE
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text()) or {}


def lock_problems(scenarios: list[Scenario]) -> list[str]:
    lock = read_lock()
    problems = []
    for s in scenarios:
        locked = lock.get(s.id)
        if locked is None:
            problems.append(f"{s.id} is new, run: python -m agenteval lock")
        elif s.version < locked["version"]:
            problems.append(f"{s.id} went back from v{locked['version']} to v{s.version}")
        elif s.version == locked["version"] and scenario_hash(s) != locked["hash"]:
            problems.append(
                f"{s.id} changed but is still v{s.version}, bump its version"
                " and run: python -m agenteval lock"
            )
        elif s.version > locked["version"]:
            problems.append(f"{s.id} is now v{s.version}, run: python -m agenteval lock")
    gone = set(lock) - {s.id for s in scenarios}
    problems += [f"{name} is in {LOCK_FILE} but its file is gone" for name in sorted(gone)]
    return problems


def write_lock(scenarios: list[Scenario]):
    lock = {s.id: {"version": s.version, "hash": scenario_hash(s)} for s in scenarios}
    header = "# written by: python -m agenteval lock. don't edit by hand\n"
    (settings.SCENARIOS_DIR / LOCK_FILE).write_text(header + yaml.safe_dump(lock, sort_keys=True))
