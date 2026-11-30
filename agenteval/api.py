# eval api, plus a small page to look at runs
#   POST /runs            start a run in the background, returns a job id
#   GET  /jobs/{id}       is it done yet
#   GET  /runs            run history (postgres)
#   GET  /runs/{id}       one run with every scenario result
#   GET  /compare/{a}/{b} regression check, a is the baseline
#   GET  /agents          agent versions and their committed baselines
#   GET  /scenarios       the scenarios and their versions
import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from agenteval import agent as agents
from agenteval import metrics, report, results_db, runner, scenarios, store, store_db, tracing

logger = logging.getLogger(__name__)

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


@asynccontextmanager
async def lifespan(app: FastAPI):
    tracing.setup_tracing("agenteval-api")
    # runs started from the page need the shop too
    await asyncio.to_thread(store.ensure_running)
    app.state.pool = await store_db.create_pool(2)
    await results_db.ensure_tables(app.state.pool)
    app.state.jobs = {}
    app.state.tasks = set()
    yield
    await app.state.pool.close()


app = FastAPI(title="Agent-Eval-Platform", lifespan=lifespan)


class RunRequest(BaseModel):
    agent: str
    mode: Literal["replay", "live"] = "replay"
    scenarios: list[str] | None = None
    tags: list[str] | None = None
    # replay defaults to as many repeats as were recorded
    repeats: int | None = Field(default=None, ge=1, le=10)


async def run_job(job: dict, body: RunRequest):
    try:
        run = await runner.run_suite(body.agent, body.mode, body.scenarios, body.tags, body.repeats)
        job["run_id"] = await results_db.save(run, app.state.pool)
        job["summary"] = run["summary"]
        job["status"] = "done"
    except Exception as e:
        logger.exception("job %s failed", job["id"])
        job["status"] = "failed"
        job["error"] = f"{e.__class__.__name__}: {e}"


@app.post("/runs", status_code=202)
async def start_run(body: RunRequest):
    if body.agent not in agents.list_agents():
        raise HTTPException(404, f"no agent version {body.agent}")
    key_name = agents.missing_key(agents.load_agent(body.agent))
    if body.mode == "live" and key_name:
        raise HTTPException(400, f"live runs need {key_name} on the server")
    job = {"id": uuid.uuid4().hex[:8], "agent": body.agent, "mode": body.mode, "status": "running"}
    app.state.jobs[job["id"]] = job
    # keep a reference to the task, or python may garbage collect it half way
    task = asyncio.create_task(run_job(job, body))
    app.state.tasks.add(task)
    task.add_done_callback(app.state.tasks.discard)
    return job


@app.get("/jobs/{job_id}")
async def get_job(job_id: str):
    job = app.state.jobs.get(job_id)
    if job is None:
        raise HTTPException(404, "no such job")
    return job


@app.get("/runs")
async def list_runs(limit: int = 50):
    return await results_db.list_runs(app.state.pool, limit)


@app.get("/runs/{run_id}")
async def get_run(run_id: int):
    run = await results_db.get_run(app.state.pool, run_id)
    if run is None:
        raise HTTPException(404, "no such run")
    return run


@app.get("/compare/{baseline_id}/{candidate_id}")
async def compare_runs(baseline_id: int, candidate_id: int):
    baseline = await results_db.get_run(app.state.pool, baseline_id)
    candidate = await results_db.get_run(app.state.pool, candidate_id)
    if baseline is None or candidate is None:
        raise HTTPException(404, "no such run")
    return metrics.compare(baseline, candidate)


@app.get("/agents")
async def list_agents():
    out = []
    for name in agents.list_agents():
        version = agents.load_agent(name)
        baseline = report.load_baseline(name)
        out.append(
            {
                "agent": name,
                "description": version.get("description", ""),
                "model": version["model"],
                "baseline": baseline["summary"] if baseline else None,
            }
        )
    return out


@app.get("/scenarios")
async def list_scenarios():
    return [
        {"id": s.id, "version": s.version, "tags": s.tags, "description": s.description}
        for s in scenarios.load_scenarios()
    ]


@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    # each agent version next to the one before it
    versions = await list_agents()
    pairs = []
    names = [v["agent"] for v in versions if v["baseline"]]
    for before, after in zip(names, names[1:], strict=False):
        pairs.append(metrics.compare(report.load_baseline(before), report.load_baseline(after)))
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "versions": versions,
            "pairs": pairs,
            "runs": await results_db.list_runs(app.state.pool, 20),
            "scenario_count": len(scenarios.load_scenarios()),
        },
    )


@app.get("/runs/{run_id}/view", response_class=HTMLResponse)
async def view_run(request: Request, run_id: int):
    run = await get_run(run_id)
    return templates.TemplateResponse(request, "run.html", {"run": run})
