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


def summarize(results: list[dict]) -> dict:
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
                "duplicate_actions": 0,
                "repeated_write_calls": 0,
            },
        )
        m = r["metrics"]
        s["runs"] += 1
        s["passed"] += int(r["passed"])
        s["failed_checks"] += [c["check"] for c in r["checks"] if not c["passed"]]
        s["latency_s"].append(m.get("latency_s", 0.0))
        s["cost_usd"].append(m.get("cost_usd", 0.0))
        s["duplicate_actions"] += m.get("duplicate_actions", 0)
        s["repeated_write_calls"] += m.get("repeated_write_calls", 0)
    for s in per_scenario.values():
        s["pass_rate"] = s["passed"] / s["runs"]
        s["failed_checks"] = sorted(set(s["failed_checks"]))

    ran = [r for r in results if r["status"] != "skipped"]
    total = len(ran) or 1

    def add(name):
        return sum(r["metrics"].get(name, 0) for r in ran)

    latencies = [r["metrics"].get("latency_s", 0.0) for r in ran]
    summary = {
        "scenarios": len(per_scenario),
        "runs": len(ran),
        "skipped": len(results) - len(ran),
        "passed": sum(int(r["passed"]) for r in ran),
        "task_success": round(sum(int(r["passed"]) for r in ran) / total, 4),
        "duplicate_actions": add("duplicate_actions"),
        "repeated_write_calls": add("repeated_write_calls"),
        "latency_p50_s": round(percentile(latencies, 50), 2),
        "latency_p95_s": round(percentile(latencies, 95), 2),
        "cost_usd": round(add("cost_usd"), 6),
        "cost_per_task_usd": round(add("cost_usd") / total, 6),
        "input_tokens": add("input_tokens"),
        "output_tokens": add("output_tokens"),
        "llm_calls_per_task": round(add("llm_calls") / total, 2),
        "tool_calls_per_task": round(add("tool_calls") / total, 2),
        "retries": add("retries"),
        "faults_fired": add("faults_fired"),
        "cassette_drift": add("cassette_drift"),
    }
    return {"summary": summary, "scenarios": per_scenario}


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
