"""HTTP API: GitHub webhook, runs, live events (SSE), demo trigger, and the built dashboard."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import db, events, github, pipeline
from .config import settings
from .demo_replay import SlowReplay

ROOT = Path(__file__).resolve().parents[2]
DEMO_REPO = ROOT / "demo" / "broken-shop"
DASHBOARD = ROOT / "frontend" / "dist"

@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init(settings.data_dir)
    yield


app = FastAPI(title="PatchFlow", version="0.1.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173"], allow_methods=["*"], allow_headers=["*"])


def start(job: dict, llm=None) -> dict:
    run_id = db.create_run(job["trigger"], job["repo"], job.get("ref"), job.get("sha"), job["title"], job.get("meta"))
    events.publish("run", {"run": db.get_run(run_id)})
    if llm is None:
        pipeline.submit(run_id, job)
    else:
        pipeline.submit(run_id, job, llm=llm)
    return {"run_id": run_id}


@app.get("/api/health")
def health():
    return {"ok": True, "sandbox": settings.sandbox, "model": settings.model,
            "llm_configured": bool(settings.anthropic_api_key), "demo_replay": settings.demo_replay, "github_configured": bool(settings.github_token)}


@app.post("/webhook/github")
async def webhook(request: Request):
    body = await request.body()
    if not github.verify_signature(body, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(401, "bad signature")
    event = request.headers.get("X-GitHub-Event", "")
    if event == "ping":
        return {"ok": True, "pong": True}
    job = github.parse_event(event, json.loads(body))
    if not job:
        return {"ok": True, "ignored": True}
    if not settings.repo_allowed(job["repo"]):
        return JSONResponse({"ok": False, "reason": "repo not in SELFHEAL_ALLOWED_REPOS"}, status_code=202)
    return {"ok": True, **start(job)}


class ManualRun(BaseModel):
    repo: str          # owner/name
    sha: str
    ref: str = "main"


@app.post("/api/runs")
def manual_run(req: ManualRun):
    if not settings.repo_allowed(req.repo):
        raise HTTPException(403, "repo not allowed")
    return start({"trigger": "manual", "repo": req.repo, "ref": req.ref, "sha": req.sha,
                  "title": f"Manual heal of {req.repo}@{req.sha[:8]}", "meta": {}})


@app.post("/api/demo")
def demo_run():
    """Heal the bundled demo repo (no GitHub needed). Needs an LLM key."""
    if not DEMO_REPO.exists():
        raise HTTPException(404, "demo repo missing")
    replay = settings.demo_replay
    if not replay and not settings.anthropic_api_key:
        raise HTTPException(400, "Set SELFHEAL_ANTHROPIC_API_KEY, or SELFHEAL_DEMO_REPLAY=true to replay a recorded session")
    return start({"trigger": "demo", "repo": "demo/broken-shop", "ref": "main", "sha": None,
                  "title": "Demo: broken checkout discount" + (" (replay)" if replay else ""),
                  "local_path": str(DEMO_REPO), "meta": {"replay": replay}},
                 llm=SlowReplay() if replay else None)


@app.get("/api/runs")
def runs():
    return db.list_runs()


@app.get("/api/runs/{run_id}")
def run(run_id: str):
    r = db.get_run(run_id)
    if not r:
        raise HTTPException(404)
    return {**r, "events": db.get_events(run_id)}


@app.get("/api/stream")
async def stream(request: Request):
    q = events.subscribe(asyncio.get_running_loop())

    async def gen():
        try:
            yield "retry: 2000\n\n"
            while not await request.is_disconnected():
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=15)
                    yield f"data: {json.dumps(msg)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            events.unsubscribe(q)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


if DASHBOARD.exists():
    app.mount("/assets", StaticFiles(directory=DASHBOARD / "assets"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str):
        return FileResponse(DASHBOARD / "index.html")
