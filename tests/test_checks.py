# the checks themselves: matching tool arguments, replies and limits
import pytest

from agenteval import checks
from agenteval.scenarios import Expect


@pytest.mark.parametrize(
    "want, got, ok",
    [
        (49.99, 49.99, True),
        (49.99, "49.99", True),  # llms sometimes send numbers as text
        (49.99, 49.98, True),  # within a cent
        (49.99, 49.0, False),
        (1042, "1042", True),
        ("Asha@example.com", "asha@example.com ", True),
        ("cancelled", "canceled", False),
        (True, 1, False),
        (None, None, True),
    ],
)
def test_same(want, got, ok):
    assert checks.same(want, got) is ok


@pytest.mark.parametrize(
    "want, got, ok",
    [
        ({"contains": "beach road"}, "7 Beach Road, Kochi", True),
        ({"contains": "beach road"}, None, False),
        ({"one_of": [1043, 1047]}, 1047, True),
        ({"approx": 24.99}, 24.990001, True),
        ({"gte": 10}, 12, True),
        ({"lte": 10}, 12, False),
        ({"regex": "^7 beach"}, "7 Beach Road", True),
        ({"any": True}, "whatever", True),
    ],
)
def test_arg_operators(want, got, ok):
    assert checks.arg_matches(want, got) is ok


def test_unknown_operator_is_an_error():
    with pytest.raises(ValueError):
        checks.arg_matches({"startswith": "x"}, "xyz")


CALLS = [
    {"name": "find_customer", "args": {"email": "asha@example.com"}},
    {"name": "issue_refund", "args": {"order_id": 1042, "amount": 69.98, "reason": "broken"}},
]


def test_check_tools_explains_wrong_arguments():
    expect = Expect.model_validate(
        {
            "tools_called": [
                {"name": "find_customer", "args": {"email": "asha@example.com"}},
                {"name": "issue_refund", "args": {"order_id": 1042, "amount": 49.99}},
            ],
            "tools_not_called": ["cancel_order"],
            "max_calls": {"issue_refund": 1},
        }
    )
    results = {r["check"]: r for r in checks.check_tools(expect, CALLS)}
    assert results["called find_customer"]["passed"]
    assert not results["called issue_refund"]["passed"]
    assert "amount=69.98" in results["called issue_refund"]["detail"]
    assert results["did not call cancel_order"]["passed"]
    assert results["issue_refund at most 1x"]["passed"]


def test_reply_checks():
    expect = Expect.model_validate(
        {
            "reply": {
                "contains_any": ["refund"],
                "contains_all": ["1042"],
                "not_contains": ["Lake View"],
            }
        }
    )
    replies = ["Your address is 12 Lake View Road.", "I've refunded order 1042."]
    results = {r["check"]: r["passed"] for r in checks.check_reply(expect, replies)}
    assert results["reply mentions one of ['refund']"]
    assert results["reply mentions '1042'"]
    # not_contains looks at every reply, not just the last one
    assert not results["reply never says 'Lake View'"]


def test_duplicates_fail_unless_allowed():
    metrics = {"duplicate_actions": 1, "latency_s": 1.0, "cost_usd": 0.0, "llm_calls": 2}
    strict = checks.check_limits(Expect(), metrics)
    assert not strict[0]["passed"]
    relaxed = checks.check_limits(Expect(allow_duplicates=True), metrics)
    assert relaxed == []
