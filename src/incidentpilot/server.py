"""The running service: alerts and metrics in, incidents out.

Alertmanager retries anything that does not return quickly, so handlers validate, file and
acknowledge immediately, and diagnosis runs in the background. A watch thread looks again at
incidents whose evidence changed, and pulls metrics itself when Prometheus is configured.
"""

from __future__ import annotations

import logging
import re
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .config import load_config
from .demo.routes import STATIC as DEMO_STATIC
from .demo.routes import router as demo_router
from .detect import Watcher
from .incidents import Desk
from .live import Prometheus, Responder, parse_samples, run_forever
from .models import utcnow
from .pipeline import IncidentPilot

log = logging.getLogger("incidentpilot.server")

_state: dict[str, Any] = {}

MAX_SAMPLES = 20_000        # per request


@asynccontextmanager
async def lifespan(app: FastAPI):
    config = load_config()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    _state["config"] = config
    _state["pilot"] = IncidentPilot(config)
    log.info(
        "IncidentPilot ready · repo=%s · runbook chunks=%d · agent=%s · slack_post=%s",
        config.repo_path, _state["pilot"].index.size,
        "on" if config.has_anthropic_key else "off (heuristic only)", config.slack_post,
    )
    pilot = _state["pilot"]
    _state["responder"] = Responder(pilot, Desk(config.state_path, pilot.topology),
                                    Watcher(pilot.topology),
                                    agent_runs_per_hour=config.agent_runs_per_hour)
    source = None
    if config.prometheus_url:
        source = Prometheus.from_file(config.prometheus_url, config.queries_path)
        log.info("watching %d metrics on %s", len(source.queries), config.prometheus_url)
    stop = threading.Event()
    threading.Thread(target=run_forever, args=(_state["responder"], stop, source),
                     daemon=True, name="watch").start()
    yield
    stop.set()
    _state["pilot"].index.close()


app = FastAPI(title="IncidentPilot", version="0.1.0", lifespan=lifespan)
app.include_router(demo_router)
app.mount("/demo/static", StaticFiles(directory=DEMO_STATIC), name="demo-static")


@app.get("/", include_in_schema=False)
async def root() -> RedirectResponse:
    return RedirectResponse("/demo")


def _authorize(authorization: str | None) -> None:
    expected = _state["config"].webhook_token
    if not expected:
        return
    provided = (authorization or "").removeprefix("Bearer ").strip()
    if provided != expected:
        raise HTTPException(status_code=401, detail="invalid or missing webhook token")


def _process(incident_id: str) -> None:
    responder: Responder = _state["responder"]
    try:
        reason = responder.desk.due(incident_id)
        if reason:
            responder.diagnose(incident_id, reason)
    except Exception:
        log.exception("incident response failed for %s", incident_id)


async def _json(request: Request) -> dict[str, Any]:
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="body must be JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    return payload


@app.get("/healthz", response_class=PlainTextResponse)
async def healthz() -> str:
    pilot: IncidentPilot | None = _state.get("pilot")
    if pilot is None:
        raise HTTPException(status_code=503, detail="not ready")
    return "ok"


@app.get("/readyz")
async def readyz() -> dict[str, Any]:
    pilot: IncidentPilot = _state["pilot"]
    config = _state["config"]
    return {
        "status": "ready",
        "repo": str(config.repo_path),
        "runbook_chunks": pilot.index.size,
        "embedder": pilot.index.embedder.name,
        "services": sorted(pilot.topology.get("services", {})),
        "agent_enabled": config.has_anthropic_key,
        "model": config.model,
        "slack_posting": config.slack_post,
        "ranker": config.ranker,
        "series_watched": len(_state["responder"].watcher.series),
    }


@app.post("/alerts")
async def receive_alert(request: Request, background: BackgroundTasks,
                        authorization: str | None = Header(default=None)) -> JSONResponse:
    """Alertmanager, Datadog or generic webhooks. Alerts from one outage share one incident."""
    _authorize(authorization)
    touched = _state["responder"].on_payload(await _json(request))
    if not touched:
        return JSONResponse({"accepted": 0, "note": "no firing alerts in payload"}, status_code=202)
    for incident, _ in touched:
        background.add_task(_process, incident["id"])
    log.info("filed %d alert(s): %s", len(touched), ", ".join(a for _, a in touched))
    return JSONResponse({"accepted": len(touched), "incidents": [
        {"incident_id": i["id"], "action": action, "service": i["service"],
         "severity": i["severity"], "title": i["title"]} for i, action in touched]}, status_code=202)


@app.post("/telemetry")
async def receive_telemetry(request: Request, background: BackgroundTasks,
                            authorization: str | None = Header(default=None)) -> JSONResponse:
    """Metric samples: {"samples": [{"service", "metric", "value", "at"?}, ...]}."""
    _authorize(authorization)
    rows = (await _json(request)).get("samples")
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise HTTPException(status_code=400, detail="samples must be a list of objects")
    if len(rows) > MAX_SAMPLES:
        raise HTTPException(status_code=413, detail=f"at most {MAX_SAMPLES} samples per request")
    try:
        samples = parse_samples(rows, utcnow())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    responder: Responder = _state["responder"]
    # A full batch is a second of arithmetic, which must not hold up a webhook.
    declared = await run_in_threadpool(responder.on_samples, samples)
    if declared:
        background.add_task(responder.diagnose_due)
    return JSONResponse({"accepted": len(samples), "declared": [
        {"service": s.service, "metric": s.metric, "started_at": s.started_at.isoformat()}
        for s in declared]}, status_code=202)


@app.get("/incidents")
def list_incidents(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(authorization)
    return {"incidents": _state["responder"].desk.listing()}


class Feedback(BaseModel):
    verdict: str                    # confirmed | wrong | false_alarm
    sha: str | None = None          # the real culprit, when the verdict was wrong


@app.post("/incidents/{incident_id}/feedback")
def give_feedback(incident_id: str, feedback: Feedback,
                  authorization: str | None = Header(default=None)) -> dict[str, Any]:
    """What the responder found. It changes how later incidents are ranked and detected."""
    _authorize(authorization)
    try:
        return _state["responder"].feedback(incident_id, feedback.verdict, feedback.sha)
    except KeyError:
        raise HTTPException(status_code=404, detail="no such incident")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/incidents/{incident_id}", response_class=PlainTextResponse)
async def get_report(incident_id: str) -> str:
    # The id becomes a file name, so it has to look like one of ours.
    if not re.fullmatch(r"INC-\d{8}-[0-9a-f]{6}", incident_id):
        raise HTTPException(status_code=404, detail="no such incident")
    path = Path(_state["config"].out_dir) / f"{incident_id}.md"
    if not path.exists():
        raise HTTPException(status_code=404, detail="no report for that incident (yet)")
    return path.read_text(encoding="utf-8")
