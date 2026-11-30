# the numbers for a whole run, and the regression check between two runs.
# runs are only compared on scenarios they both ran at the same scenario version,
# so adding or changing a scenario never shows up as a regression by itself

# REGRESSION RULES
# change these if your agent is noisier than mine
MAX_SUCCESS_DROP = 0.0  # task success may not go down at all
MAX_NEW_DUPLICATES = 0  # not one more duplicate write
MAX_LATENCY_INCREASE = 0.25  # p95 latency may grow 25% ...
MIN_LATENCY_DELTA_S = 1.0  # ... and changes under a second are noise anyway
MAX_COST_INCREASE = 0.20  # cost per task may grow 20%


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(p / 100 * (len(ordered) - 1))))
    return ordered[index]


# per scenario counters that just add up over runs
COUNTED = (
    "duplicate_actions",
    "repeated_write_calls",
    "input_tokens",
    "output_tokens",
    "llm_calls",
    "tool_calls",
    "retries",
    "faults_fired",
    "cassette_drift",
)


def scenario_stats(results: list[dict]) -> dict:
    # per scenario first, a scenario run several times gets a pass rate
    per_scenario = {}
    for r in results:
        if r["status"] == "skipped":
            continue
        s = per_scenario.setdefault(
            r["key"],
            {
                "scenario": r["scenario"],
                "version": r["scenario_version"],
                "runs": 0,
                "passed": 0,
                "failed_checks": [],
                "latency_s": [],
                "cost_usd": [],
                **{name: 0 for name in COUNTED},
            },
        )
        m = r["metrics"]
        s["runs"] += 1
        s["passed"] += int(r["passed"])
        s["failed_checks"] += [c["check"] for c in r["checks"] if not c["passed"]]
        s["latency_s"].append(m.get("latency_s", 0.0))
        s["cost_usd"].append(m.get("cost_usd", 0.0))
        for name in COUNTED:
            s[name] += m.get(name, 0)
    for s in per_scenario.values():
        s["pass_rate"] = s["passed"] / s["runs"]
        s["failed_checks"] = sorted(set(s["failed_checks"]))
    return per_scenario


def summary_of(per_scenario: dict, skipped: int = 0) -> dict:
    # the headline numbers, worked out from the per scenario stats so a baseline
    # can be updated one scenario at a time
    scenarios = list(per_scenario.values())
    runs = sum(s["runs"] for s in scenarios)
    total = runs or 1
    passed = sum(s["passed"] for s in scenarios)
    latencies = [x for s in scenarios for x in s["latency_s"]]
    cost = sum(x for s in scenarios for x in s["cost_usd"])

    def add(name):
        return sum(s.get(name, 0) for s in scenarios)

    return {
        "scenarios": len(scenarios),
        "runs": runs,
        "skipped": skipped,
        "passed": passed,
        "task_success": round(passed / total, 4),
        "duplicate_actions": add("duplicate_actions"),
        "repeated_write_calls": add("repeated_write_calls"),
        "latency_p50_s": round(percentile(latencies, 50), 2),
        "latency_p95_s": round(percentile(latencies, 95), 2),
        "cost_usd": round(cost, 6),
        "cost_per_task_usd": round(cost / total, 6),
        "input_tokens": add("input_tokens"),
        "output_tokens": add("output_tokens"),
        "llm_calls_per_task": round(add("llm_calls") / total, 2),
        "tool_calls_per_task": round(add("tool_calls") / total, 2),
        "retries": add("retries"),
        "faults_fired": add("faults_fired"),
        "cassette_drift": add("cassette_drift"),
    }


def summarize(results: list[dict]) -> dict:
    per_scenario = scenario_stats(results)
    skipped = sum(1 for r in results if r["status"] == "skipped")
    return {"summary": summary_of(per_scenario, skipped), "scenarios": per_scenario}


def common_numbers(run: dict, keys: list[str]) -> dict:
    # the headline numbers again, but only over the scenarios both runs share
    scenarios = [run["scenarios"][k] for k in keys]
    runs = sum(s["runs"] for s in scenarios) or 1
    latencies = [x for s in scenarios for x in s["latency_s"]]
    return {
        "task_success": sum(s["passed"] for s in scenarios) / runs,
        "duplicate_actions": sum(s["duplicate_actions"] for s in scenarios),
        "latency_p95_s": percentile(latencies, 95),
        "cost_per_task_usd": sum(x for s in scenarios for x in s["cost_usd"]) / runs,
    }


def compare(baseline: dict, candidate: dict) -> dict:
    base_ids = {s["scenario"]: k for k, s in baseline["scenarios"].items()}
    cand_ids = {s["scenario"]: k for k, s in candidate["scenarios"].items()}
    shared = sorted(set(baseline["scenarios"]) & set(candidate["scenarios"]))
    # same scenario, different version: not comparable
    changed = sorted(
        f"{name} ({base_ids[name]} vs {cand_ids[name]})"
        for name in set(base_ids) & set(cand_ids)
        if base_ids[name] != cand_ids[name]
    )

    b = common_numbers(baseline, shared)
    c = common_numbers(candidate, shared)
    latency_limit = max(
        b["latency_p95_s"] * (1 + MAX_LATENCY_INCREASE), b["latency_p95_s"] + MIN_LATENCY_DELTA_S
    )
    rows = [
        {
            "metric": "task success",
            "baseline": b["task_success"],
            "candidate": c["task_success"],
            "ok": c["task_success"] >= b["task_success"] - MAX_SUCCESS_DROP - 1e-9,
        },
        {
            "metric": "duplicate actions",
            "baseline": b["duplicate_actions"],
            "candidate": c["duplicate_actions"],
            "ok": c["duplicate_actions"] <= b["duplicate_actions"] + MAX_NEW_DUPLICATES,
        },
        {
            "metric": "latency p95 (s)",
            "baseline": b["latency_p95_s"],
            "candidate": c["latency_p95_s"],
            "ok": c["latency_p95_s"] <= latency_limit,
        },
        {
            "metric": "cost per task ($)",
            "baseline": b["cost_per_task_usd"],
            "candidate": c["cost_per_task_usd"],
            "ok": c["cost_per_task_usd"] <= b["cost_per_task_usd"] * (1 + MAX_COST_INCREASE) + 1e-9,
        },
    ]

    # scenario by scenario: what broke and what got fixed
    broke, fixed = [], []
    for key in shared:
        before = baseline["scenarios"][key]["pass_rate"]
        after = candidate["scenarios"][key]["pass_rate"]
        if after < before:
            broke.append(
                {
                    "scenario": key,
                    "baseline": before,
                    "candidate": after,
                    "failed_checks": candidate["scenarios"][key]["failed_checks"],
                }
            )
        elif after > before:
            fixed.append({"scenario": key, "baseline": before, "candidate": after})

    return {
        "baseline": label(baseline),
        "candidate": label(candidate),
        "compared_scenarios": len(shared),
        "rows": rows,
        "broke": broke,
        "fixed": fixed,
        "not_compared": changed,
        "regressed": bool(broke) or not all(r["ok"] for r in rows),
    }


def label(run: dict) -> str:
    return f"{run.get('agent', '?')} ({run.get('mode', '?')}, {run.get('git_sha') or 'no git'})"
