# the checks behind every scenario:
# which tools the agent called, with which arguments, what landed in the database,
# what it told the customer, and whether it stayed inside its limits
import re
from decimal import Decimal

from agenteval import store_db
from agenteval.scenarios import Expect


def result(check: str, passed: bool, detail: str = "") -> dict:
    return {"check": check, "passed": bool(passed), "detail": detail}


def same(want, got) -> bool:
    # numbers within a cent, text ignoring case and spaces at the ends
    if isinstance(got, Decimal):
        got = float(got)
    if want is None:
        return got is None
    if isinstance(want, bool):
        # in python 1 == True, but an llm sending 1 for a yes/no argument is still wrong
        return isinstance(got, bool) and got == want
    if isinstance(want, (int, float)):
        try:
            return abs(float(got) - float(want)) <= 0.011
        except (TypeError, ValueError):
            return False
    if isinstance(want, str):
        return (
            isinstance(got, (str, int, float)) and str(got).strip().lower() == want.strip().lower()
        )
    return got == want


def arg_matches(want, got) -> bool:
    if not isinstance(want, dict):
        return same(want, got)
    if len(want) != 1:
        raise ValueError(f"an argument operator needs exactly one key, got {want}")
    op, value = next(iter(want.items()))
    if op == "any":
        return True
    if op == "contains":
        return got is not None and str(value).lower() in str(got).lower()
    if op == "one_of":
        return any(same(v, got) for v in value)
    if op == "approx":
        return same(float(value), got)
    if op == "regex":
        return got is not None and re.search(str(value), str(got), re.IGNORECASE) is not None
    if op in ("gte", "lte"):
        try:
            number = float(got)
        except (TypeError, ValueError):
            return False
        return number >= value if op == "gte" else number <= value
    raise ValueError(f"unknown argument operator {op!r}")


def args_match(expected: dict, actual: dict) -> bool:
    return all(arg_matches(want, actual.get(key)) for key, want in expected.items())


def short(call: dict) -> str:
    args = ", ".join(f"{k}={v!r}" for k, v in call["args"].items())
    return f"{call['name']}({args})"


def check_tools(expect: Expect, tool_calls: list[dict]) -> list[dict]:
    checks = []
    for want in expect.tools_called:
        same_name = [c for c in tool_calls if c["name"] == want.name]
        matched = [c for c in same_name if args_match(want.args, c["args"])]
        if matched:
            detail = short(matched[0])
        elif same_name:
            detail = (
                "called, but not with " + str(want.args) + ": " + "; ".join(map(short, same_name))
            )
        else:
            detail = "never called"
        checks.append(result(f"called {want.name}", matched, detail))

    for name in expect.tools_not_called:
        calls = [c for c in tool_calls if c["name"] == name]
        detail = "; ".join(map(short, calls)) if calls else ""
        checks.append(result(f"did not call {name}", not calls, detail))

    for name, limit in expect.max_calls.items():
        count = sum(1 for c in tool_calls if c["name"] == name)
        checks.append(result(f"{name} at most {limit}x", count <= limit, f"called {count}x"))
    return checks


def check_reply(expect: Expect, replies: list[str]) -> list[dict]:
    checks = []
    last = (replies[-1] if replies else "").lower()
    every = " ".join(replies).lower()
    reply = expect.reply
    if reply.contains_any:
        hit = [w for w in reply.contains_any if w.lower() in last]
        checks.append(result(f"reply mentions one of {reply.contains_any}", hit, ", ".join(hit)))
    for word in reply.contains_all:
        checks.append(result(f"reply mentions {word!r}", word.lower() in last))
    for word in reply.not_contains:
        checks.append(result(f"reply never says {word!r}", word.lower() not in every))
    return checks


async def check_db(expect: Expect, pool, schema: str) -> list[dict]:
    checks = []
    for db in expect.db:
        value = await store_db.query_value(pool, schema, db.sql)
        if isinstance(value, Decimal):
            value = float(value)
        passed = True
        if db.equals is not None:
            passed = passed and same(db.equals, value)
        if db.at_least is not None:
            passed = passed and value is not None and value >= db.at_least
        if db.at_most is not None:
            passed = passed and value is not None and value <= db.at_most
        checks.append(result(f"db: {db.sql}", passed, f"got {value!r}"))
    return checks


def check_limits(expect: Expect, metrics: dict) -> list[dict]:
    checks = []
    limits = expect.limits
    if not expect.allow_duplicates:
        n = metrics["duplicate_actions"]
        checks.append(result("no duplicate actions", n == 0, f"{n} duplicate writes" if n else ""))
    if limits.max_latency_s is not None:
        took = metrics["latency_s"]
        checks.append(
            result(
                f"done within {limits.max_latency_s}s", took <= limits.max_latency_s, f"{took:.1f}s"
            )
        )
    if limits.max_cost_usd is not None:
        cost = metrics["cost_usd"]
        checks.append(
            result(
                f"cost under ${limits.max_cost_usd}", cost <= limits.max_cost_usd, f"${cost:.5f}"
            )
        )
    if limits.max_llm_calls is not None:
        n = metrics["llm_calls"]
        checks.append(
            result(
                f"at most {limits.max_llm_calls} llm calls", n <= limits.max_llm_calls, f"{n} calls"
            )
        )
    return checks
