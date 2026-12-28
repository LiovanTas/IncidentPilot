"""HTTP surface for the demo pages: /demo, /demo/watch, and a small JSON + SSE API."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from ..config import load_config
from . import scenarios as scenario_mod
from . import watch as watch_mod
from .runs import RunManager, load_recording
from .workspace import DEMO_REPO, repo_available

STATIC = Path(__file__).resolve().parent / "static"


def _only_as_a_demo() -> None:
    if not load_config().demo:
        raise HTTPException(status_code=404, detail="the demo pages are only there under `incidentpilot demo`")


router = APIRouter(dependencies=[Depends(_only_as_a_demo)])
manager = RunManager()
watches = watch_mod.WatchManager()
_SSE = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


class RunRequest(BaseModel):
    scenario: str
    mode: str = "replay"
    speed: float = 1.0


class WatchRequest(BaseModel):
    fault: str
    speed: float = 1.0


def _demo_repo() -> Path | None:
    return DEMO_REPO if (DEMO_REPO / ".git").exists() else None


@router.get("/demo", include_in_schema=False)
def demo_page() -> FileResponse:
    return FileResponse(STATIC / "index.html")


@router.get("/api/demo/scenarios")
def list_scenarios() -> dict[str, Any]:
    config = load_config()
    items = []
    for scenario in scenario_mod.load(_demo_repo()):
        recording = load_recording(scenario.id)
        items.append({
            **scenario.to_dict(),
            "recorded_at": recording.get("recorded_at") if recording else None,
            "recorded_model": recording.get("model") if recording else None,
            "live_ready": repo_available(scenario.repo),
        })
    return {"scenarios": items, "live_enabled": config.has_anthropic_key,
            "model": config.model}


@router.post("/api/demo/runs")
def start_run(request: RunRequest) -> dict[str, Any]:
    if request.mode not in ("replay", "live"):
        raise HTTPException(status_code=400, detail="mode must be replay or live")
    scenario = scenario_mod.get(request.scenario, _demo_repo())
    if scenario is None:
        raise HTTPException(status_code=404, detail="unknown scenario")
    # 0 means instant: skip the recorded pauses and go straight to the result.
    speed = 0.0 if request.speed <= 0 else min(max(request.speed, 0.25), 8.0)
    run = manager.start(scenario, request.mode, speed)
    return {"run_id": run.id}


@router.get("/api/demo/runs/{run_id}/events")
def run_events(run_id: str) -> StreamingResponse:
    run = manager.runs.get(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="unknown run")
    return StreamingResponse(run.stream(), media_type="text/event-stream", headers=_SSE)


# ------------------------------------------------------------------------- the watch


@router.get("/demo/watch", include_in_schema=False)
def watch_page() -> FileResponse:
    return FileResponse(STATIC / "watch.html")


@router.get("/api/demo/watch")
def list_faults() -> dict[str, Any]:
    return {"faults": watch_mod.listing()}


@router.post("/api/demo/watch")
def start_watch(request: WatchRequest) -> dict[str, Any]:
    try:
        watch = watches.start(request.fault, min(max(request.speed, 0.25), 8.0))
    except KeyError:
        raise HTTPException(status_code=404, detail="unknown fault") from None
    return {"watch_id": watch.id}


def _watch(watch_id: str) -> watch_mod.Watch:
    try:
        return watches.get(watch_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="that watch has ended") from None


@router.post("/api/demo/watch/{watch_id}/{action}")
def act_on_watch(watch_id: str, action: str) -> dict[str, Any]:
    if action not in ("break", "fix"):
        raise HTTPException(status_code=404, detail="action must be break or fix")
    try:
        _watch(watch_id).ask(action)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True}


@router.get("/api/demo/watch/{watch_id}/events")
def watch_events(watch_id: str) -> StreamingResponse:
    return StreamingResponse(_watch(watch_id).events(), media_type="text/event-stream", headers=_SSE)
