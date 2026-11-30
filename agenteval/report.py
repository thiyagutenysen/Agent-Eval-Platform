# reports: markdown for people (terminal, github job summary) and json for machines
import json
from datetime import UTC, datetime
from pathlib import Path

from agenteval import metrics, settings


def money(value: float) -> str:
    return f"${value:.5f}"


def percent(value: float) -> str:
    return f"{value * 100:.0f}%"


def run_markdown(run: dict) -> str:
    s = run["summary"]
    lines = [
        f"### agent {run['agent']} ({run['mode']}, {run['model']})",
        "",
        "| task success | duplicate actions | latency p50 / p95 | cost per task"
        " | tokens in / out |",
        "|---|---|---|---|---|",
        f"| {percent(s['task_success'])} ({s['passed']}/{s['runs']}) | {s['duplicate_actions']}"
        f" | {s['latency_p50_s']}s / {s['latency_p95_s']}s | {money(s['cost_per_task_usd'])}"
        f" | {s['input_tokens']:,} / {s['output_tokens']:,} |",
        "",
    ]
    if s["skipped"]:
        lines.append(f"{s['skipped']} scenario runs skipped because they have no recording yet.\n")
    if s["cassette_drift"]:
        lines.append(
            f"{s['cassette_drift']} llm calls got a different question than when recorded,"
            " the cassettes need recording again.\n"
        )

    failed = [(k, v) for k, v in run["scenarios"].items() if v["pass_rate"] < 1]
    if failed:
        lines += ["| failed scenario | pass rate | failed checks |", "|---|---|---|"]
        for key, v in sorted(failed):
            lines.append(
                f"| {key} | {percent(v['pass_rate'])} | {'<br>'.join(v['failed_checks'])} |"
            )
        lines.append("")
    return "\n".join(lines)


def compare_markdown(report: dict) -> str:
    verdict = "REGRESSION" if report["regressed"] else "no regression"
    lines = [
        f"### {report['candidate']} vs {report['baseline']}: {verdict}",
        "",
        f"compared on {report['compared_scenarios']} scenarios that both runs share",
        "",
        "| metric | baseline | candidate | ok |",
        "|---|---|---|---|",
    ]
    for row in report["rows"]:
        if "cost" in row["metric"]:
            before, after = money(row["baseline"]), money(row["candidate"])
        elif "success" in row["metric"]:
            before, after = percent(row["baseline"]), percent(row["candidate"])
        else:
            before, after = f"{row['baseline']:g}", f"{row['candidate']:g}"
        lines.append(f"| {row['metric']} | {before} | {after} | {'yes' if row['ok'] else 'NO'} |")
    lines.append("")
    if report["broke"]:
        lines += ["| broke | was | now | failed checks |", "|---|---|---|---|"]
        for b in report["broke"]:
            lines.append(
                f"| {b['scenario']} | {percent(b['baseline'])} | {percent(b['candidate'])}"
                f" | {'<br>'.join(b['failed_checks'])} |"
            )
        lines.append("")
    if report["fixed"]:
        lines.append("fixed: " + ", ".join(f["scenario"] for f in report["fixed"]) + "\n")
    if report["not_compared"]:
        lines.append(
            "not compared (scenario version changed): " + ", ".join(report["not_compared"]) + "\n"
        )
    return "\n".join(lines)


def baseline_of(run: dict) -> dict:
    # what gets committed in results/<agent>.json: the numbers, not the transcripts
    return {key: value for key, value in run.items() if key != "results"}


def save_run(run: dict) -> Path:
    # the full run with transcripts goes to reports/ (not committed)
    settings.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    path = settings.REPORTS_DIR / f"{stamp}-{run['agent']}-{run['mode']}.json"
    path.write_text(json.dumps(run, indent=1, default=str) + "\n")
    return path


def merge_baseline(old: dict, run: dict) -> dict:
    # recording a few scenarios updates just those in the agent's baseline,
    # and drops older versions of the same scenarios
    recorded = {s["scenario"] for s in run["scenarios"].values()}
    scenarios = {k: v for k, v in old["scenarios"].items() if v["scenario"] not in recorded}
    scenarios.update(run["scenarios"])
    merged = baseline_of(run)
    merged["repeats"] = max(old.get("repeats", 1), run["repeats"])
    merged["scenarios"] = dict(sorted(scenarios.items()))
    merged["summary"] = metrics.summary_of(scenarios)
    return merged


def save_baseline(run: dict, partial: bool = False) -> Path:
    # a full recording replaces the baseline, a partial one is merged into it
    settings.RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    path = settings.RESULTS_DIR / f"{run['agent']}.json"
    old = load_baseline(run["agent"])
    baseline = merge_baseline(old, run) if partial and old else baseline_of(run)
    path.write_text(json.dumps(baseline, indent=1, default=str) + "\n")
    return path


def load_baseline(agent: str) -> dict | None:
    path = settings.RESULTS_DIR / f"{agent}.json"
    if not path.exists():
        return None
    return json.loads(path.read_text())
