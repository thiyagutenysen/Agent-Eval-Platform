# command line
#   python -m agenteval run --agent v2               replay the recorded runs (no key needed)
#   python -m agenteval run --agent v2 --mode live   real llm calls
#   python -m agenteval record --agent v2            real llm calls, saved as cassettes + baseline
#   python -m agenteval compare v1 v2                regression check between two agent versions
#   python -m agenteval lock                         after adding or changing a scenario
#   python -m agenteval store                        start the fake shop api
#   python -m agenteval serve                        start the eval api and its page
import argparse
import asyncio
import os
import sys

from agenteval import settings


def cmd_run(args) -> int:
    from agenteval import agent, metrics, report, results_db, runner

    mode = "record" if args.command == "record" else args.mode
    key_name = agent.missing_key(agent.load_agent(args.agent))
    if mode in ("live", "record") and key_name:
        print(f"live runs call the real llm, put {key_name} in .env first")
        return 2

    from agenteval import store

    store.ensure_running()
    run = asyncio.run(
        runner.run_suite(args.agent, mode, args.scenario, args.tag, args.repeats, args.concurrency)
    )
    path = report.save_run(run)
    markdown = report.run_markdown(run)
    print()
    print(markdown)
    print(f"full report: {path}")

    if args.save_db:
        run_id = asyncio.run(results_db.save(run))
        print(f"saved to postgres as run {run_id}")

    # a recording becomes the agent version's baseline, a partial one is merged in
    if mode == "record":
        from agenteval import models

        partial = bool(args.scenario or args.tag)
        print(f"baseline updated: {report.save_baseline(run, partial)}")
        for stats in run["scenarios"].values():
            models.remove_old_cassettes(args.agent, stats["scenario"], stats["version"])

    # compare with the committed baseline of the same agent version
    exit_code = 0
    baseline = report.load_baseline(args.agent)
    if baseline and mode != "record":
        compared = metrics.compare(baseline, run)
        markdown += "\n" + report.compare_markdown(compared)
        print(report.compare_markdown(compared))
        if compared["regressed"] and args.fail_on_regression:
            exit_code = 1
    write_job_summary(markdown)
    return exit_code


def cmd_compare(args) -> int:
    from agenteval import metrics, report

    base = report.load_baseline(args.baseline)
    cand = report.load_baseline(args.candidate)
    if base is None or cand is None:
        missing = args.baseline if base is None else args.candidate
        print(f"no results/{missing}.json yet, record it first:")
        print(f"  python -m agenteval record --agent {missing}")
        return 2
    compared = metrics.compare(base, cand)
    markdown = report.compare_markdown(compared)
    print(markdown)
    write_job_summary(markdown)
    return 1 if compared["regressed"] and args.fail_on_regression else 0


def cmd_lock(args) -> int:
    from agenteval import scenarios

    loaded = scenarios.load_scenarios()
    problems = scenarios.lock_problems(loaded)
    scenarios.write_lock(loaded)
    for p in problems:
        print("updated:", p)
    print(f"scenarios.lock has {len(loaded)} scenarios")
    return 0


def cmd_cleanup(args) -> int:
    from agenteval import store_db

    async def go():
        pool = await store_db.create_pool(1)
        try:
            return await store_db.drop_all_run_schemas(pool)
        finally:
            await pool.close()

    print(f"dropped {asyncio.run(go())} leftover run schemas")
    return 0


def cmd_store(args) -> int:
    import uvicorn

    uvicorn.run("agenteval.store:app", host=args.host, port=args.port, log_level="warning")
    return 0


def cmd_serve(args) -> int:
    import uvicorn

    uvicorn.run("agenteval.api:app", host=args.host, port=args.port, log_level="info")
    return 0


def write_job_summary(markdown: str):
    # on github actions the report shows up on the run's summary page
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as f:
            f.write(markdown + "\n")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="agenteval", description="test a tool-using agent")
    sub = parser.add_subparsers(dest="command", required=True)

    for name in ("run", "record"):
        p = sub.add_parser(name, help="run the scenarios" if name == "run" else "record cassettes")
        p.add_argument("--agent", required=True, help="agent version, a file in agents/")
        if name == "run":
            p.add_argument("--mode", choices=["replay", "live"], default="replay")
        p.add_argument("--scenario", action="append", help="only this scenario (repeatable)")
        p.add_argument("--tag", action="append", help="only scenarios with this tag (repeatable)")
        p.add_argument(
            "--repeats",
            type=int,
            help="run every scenario this many times (replay: as many as were recorded)",
        )
        p.add_argument("--concurrency", type=int, default=settings.CONCURRENCY)
        p.add_argument("--save-db", action="store_true", help="also save the run in postgres")
        p.add_argument("--fail-on-regression", action="store_true", help="exit 1 on a regression")
        p.set_defaults(func=cmd_run)

    p = sub.add_parser("compare", help="compare the baselines of two agent versions")
    p.add_argument("baseline")
    p.add_argument("candidate")
    p.add_argument("--fail-on-regression", action="store_true")
    p.set_defaults(func=cmd_compare)

    sub.add_parser("lock", help="update scenarios.lock").set_defaults(func=cmd_lock)
    sub.add_parser("cleanup", help="drop leftover run schemas").set_defaults(func=cmd_cleanup)

    p = sub.add_parser("store", help="start the fake shop api")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8001)
    p.set_defaults(func=cmd_store)

    p = sub.add_parser("serve", help="start the eval api and page")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.set_defaults(func=cmd_serve)

    args = parser.parse_args(argv)
    settings.setup_logging()
    from agenteval import tracing

    tracing.setup_tracing(f"agenteval-{args.command}")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
