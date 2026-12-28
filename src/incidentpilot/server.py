"""The running service: alerts, telemetry and changes in, incidents out.

Alertmanager retries anything that does not return quickly, so handlers validate, file and
acknowledge immediately, and diagnosis runs in the background. A watch thread looks again at
incidents whose evidence changed, and pulls metrics and logs itself where it is told to.

Telemetry   POST /v1/traces, /v1/logs, /v1/metrics (OTLP over HTTP), /telemetry, /logs
Changes     POST /changes (GitHub, Argo CD, LaunchDarkly, Kubernetes events, or anything generic)
Incidents   POST /alerts; GET /incidents, /incidents/{id}, .../postmortem, .../remediation;
            POST .../ack, .../feedback, .../remediation; POST /investigate
Itself      GET /healthz, /readyz, /metrics, /audit
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import otlp, otlp_protobuf, postmortem, remediate, slack
from .changes import parse_change
from .config import load_config
from .demo.routes import STATIC as DEMO_STATIC
from .demo.routes import router as demo_router
from .detect import Watcher
from .incidents import Desk, Incident
from .investigate import in_words, investigate
from .live import Loki, Prometheus, Responder, parse_logs, parse_samples, run_forever
from .models import parse_ts, utcnow
from .paging import Pager
from .pipeline import IncidentPilot
from .redact import redact
from .selfmetrics import metrics
from .store import Store

log = logging.getLogger("incidentpilot.server")

_state: dict[str, Any] = {}

MAX_SAMPLES = 20_000        # per request, of samples or log lines


@asynccontextmanager
async def lifespan(app: FastAPI):
    config = load_config()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    store = Store(config.telemetry_path) if config.telemetry_path else None
    _state["config"], _state["store"], _state["otlp"] = config, store, otlp.MetricReader()
    _state["pilot"] = pilot = IncidentPilot(config, telemetry=store)
    log.info(
        "IncidentPilot ready · repo=%s · runbook chunks=%d · agent=%s · slack_post=%s · telemetry=%s",
        config.repo_path, pilot.index.size,
        "on" if config.has_anthropic_key else "off (heuristic only)", config.slack_post,
        config.telemetry_path or "off",
    )
    if not config.webhook_token:
        log.warning("INCIDENTPILOT_WEBHOOK_TOKEN is not set: anybody who can reach this port can use it")
    say = (lambda text: slack.post_text(text, config.slack_channel)) \
        if config.slack_post and os.environ.get("SLACK_BOT_TOKEN") else None
    _state["responder"] = Responder(
        pilot, Desk(config.state_path, pilot.topology), Watcher(pilot.topology),
        agent_runs_per_hour=config.agent_runs_per_hour, store=store, pager=Pager(config.pagerduty_key),
        escalate_after=config.escalation_minutes, say=say, retention_days=config.retention_days,
        raw_days=config.raw_days)
    source = loki = None
    if config.prometheus_url:
        source = Prometheus.from_file(config.prometheus_url, config.queries_path)
        log.info("watching %d metrics on %s", len(source.queries), config.prometheus_url)
    if config.loki_url and store:
        loki = Loki(config.loki_url, config.loki_query, config.loki_label)
        log.info("reading logs from %s", config.loki_url)
    stop = threading.Event()
    watch = threading.Thread(target=run_forever, args=(_state["responder"], stop, source),
                             kwargs={"loki": loki}, daemon=True, name="watch")
    watch.start()
    yield
    stop.set()
    watch.join(timeout=10)
    pilot.index.close()
    if store:
        store.close()


app = FastAPI(title="IncidentPilot", version="0.2.0", lifespan=lifespan)
app.include_router(demo_router)
app.mount("/demo/static", StaticFiles(directory=DEMO_STATIC), name="demo-static")


@app.get("/", include_in_schema=False)
async def root() -> RedirectResponse:
    return RedirectResponse("/demo" if load_config().demo else "/readyz")


# ------------------------------------------------------------------------- requests


def _same(given: str, expected: str) -> bool:
    """Compared in constant time, so the answer does not leak how much of a guess was right."""
    return hmac.compare_digest(given.encode(), expected.encode())


def _bearer(authorization: str | None) -> str:
    return (authorization or "").removeprefix("Bearer ").strip()


def _authorize(authorization: str | None) -> None:
    expected = _state["config"].webhook_token
    if expected and not _same(_bearer(authorization), expected):
        metrics.add("incidentpilot_rejected_total", reason="token")
        raise HTTPException(status_code=401, detail="invalid or missing webhook token")


async def _body(request: Request) -> bytes:
    """The whole body, given up on as soon as it is too long."""
    out = bytearray()
    async for chunk in request.stream():
        out += chunk
        if len(out) > otlp.MAX_BODY:
            metrics.add("incidentpilot_rejected_total", reason="size")
            raise HTTPException(status_code=413, detail=f"at most {otlp.MAX_BODY // 2 ** 20} MB per request")
    try:
        return otlp.unpack(bytes(out), request.headers.get("content-encoding", ""))
    except otlp.BadBody as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def _object(body: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        metrics.add("incidentpilot_rejected_total", reason="format")
        raise HTTPException(status_code=400, detail="body must be JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    return payload


async def _json(request: Request) -> dict[str, Any]:
    return _object(await _body(request))


def _rows(payload: dict[str, Any], name: str) -> list[dict[str, Any]]:
    rows = payload.get(name)
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise HTTPException(status_code=400, detail=f"{name} must be a list of objects")
    if len(rows) > MAX_SAMPLES:
        raise HTTPException(status_code=413, detail=f"at most {MAX_SAMPLES} {name} per request")
    return rows


def _need_store() -> Store:
    store = _state["store"]
    if store is None:
        raise HTTPException(status_code=409, detail="storing telemetry is turned off (INCIDENTPILOT_TELEMETRY is empty)")
    return store


def _incident(incident_id: str) -> Incident:
    # The id becomes a file name in places, so it has to look like one of ours.
    found = _state["responder"].desk.incidents.get(incident_id) \
        if re.fullmatch(r"INC-\d{8}-[0-9a-f]{6}", incident_id) else None
    if found is None:
        raise HTTPException(status_code=404, detail="no such incident")
    return found


def _process(incident_id: str) -> None:
    responder: Responder = _state["responder"]
    try:
        reason = responder.desk.due(incident_id)
        if reason:
            responder.diagnose(incident_id, reason)
    except Exception:
        metrics.add("incidentpilot_diagnosis_failures_total")
        log.exception("incident response failed for %s", incident_id)


# --------------------------------------------------------------------------- itself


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
        "telemetry": bool(_state["store"]),
    }


@app.get("/metrics", response_class=PlainTextResponse)
def own_metrics(authorization: str | None = Header(default=None)) -> str:
    _authorize(authorization)
    return metrics.render()


@app.get("/audit")
def audit(limit: int = 200, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    """Who did what, newest first: verdicts, acknowledgements, feedback, approvals."""
    _authorize(authorization)
    return {"audit": _state["responder"].desk.audit_log(limit)}


# ------------------------------------------------------------------------- telemetry


PROTOBUF = "application/x-protobuf"


async def _otlp(request: Request, authorization: str | None, signal: str, read, accept) -> Response:
    """Take an export request in either encoding, and answer in the same one."""
    _authorize(authorization)
    _need_store()
    body, binary = await _body(request), "protobuf" in request.headers.get("content-type", "")

    def run() -> None:
        accept(read(otlp.from_protobuf(body, signal) if binary else _object(body)))
    try:
        await run_in_threadpool(run)
    except otlp.BadBody as exc:
        metrics.add("incidentpilot_rejected_total", reason="format")
        if binary:
            return Response(otlp_protobuf.status(str(exc)), status_code=400, media_type=PROTOBUF)
        raise HTTPException(status_code=400, detail=str(exc))
    return Response(b"", media_type=PROTOBUF) if binary else JSONResponse({})


@app.post("/v1/traces")
async def otlp_traces(request: Request, authorization: str | None = Header(default=None)) -> Response:
    return await _otlp(request, authorization, "traces", otlp.read_spans, _state["responder"].on_spans)


@app.post("/v1/logs")
async def otlp_logs(request: Request, authorization: str | None = Header(default=None)) -> Response:
    return await _otlp(request, authorization, "logs", otlp.read_logs, _state["responder"].on_logs)


@app.post("/v1/metrics")
async def otlp_metrics(request: Request, background: BackgroundTasks,
                       authorization: str | None = Header(default=None)) -> Response:
    responder: Responder = _state["responder"]

    def accept(samples) -> None:
        if responder.on_samples(samples):
            background.add_task(responder.diagnose_due)
    done = await _otlp(request, authorization, "metrics", _state["otlp"].read, accept)
    done.background = background
    return done


@app.post("/telemetry")
async def receive_telemetry(request: Request, background: BackgroundTasks,
                            authorization: str | None = Header(default=None)) -> JSONResponse:
    """Metric samples: {"samples": [{"service", "metric", "value", "at"?}, ...]}."""
    _authorize(authorization)
    rows = _rows(await _json(request), "samples")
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
        for s in declared]}, status_code=202, background=background)


@app.post("/logs")
async def receive_logs(request: Request, authorization: str | None = Header(default=None)) -> JSONResponse:
    """Log lines: {"logs": [{"service", "message", "at"?, "level"?, "trace_id"?}, ...]}."""
    _authorize(authorization)
    _need_store()
    try:
        lines = parse_logs(_rows(await _json(request), "logs"), utcnow())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    await run_in_threadpool(_state["responder"].on_logs, lines)
    return JSONResponse({"accepted": len(lines)}, status_code=202)


@app.post("/changes")
async def receive_change(request: Request, authorization: str | None = Header(default=None),
                         x_hub_signature_256: str | None = Header(default=None),
                         x_github_event: str = Header(default="")) -> JSONResponse:
    """A deploy, flag, config or infrastructure change. GitHub signs its webhooks instead of
    sending a token, so either will do."""
    body = await _body(request)
    secret = _state["config"].github_secret
    if x_hub_signature_256 and secret:
        signed = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if not _same(x_hub_signature_256, signed):
            metrics.add("incidentpilot_rejected_total", reason="signature")
            raise HTTPException(status_code=401, detail="the signature does not match")
    else:
        _authorize(authorization)
    _need_store()
    try:
        changes = parse_change(_object(body), x_github_event)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"cannot read that change: {exc}")
    await run_in_threadpool(_state["responder"].on_changes, changes)
    return JSONResponse({"accepted": len(changes), "ids": [c.id for c in changes]}, status_code=202)


# ------------------------------------------------------------------------- incidents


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
         "severity": i["severity"], "title": i["title"]} for i, action in touched]}, status_code=202,
        background=background)


class Question(BaseModel):
    at: str | None = None           # when the trouble began; default 15 minutes ago


@app.post("/investigate", response_class=PlainTextResponse)
def look_now(question: Question, authorization: str | None = Header(default=None)) -> str:
    """What changed around a moment, without an alert, an incident or a model."""
    _authorize(authorization)
    store, now = _need_store(), utcnow()
    try:
        onset = parse_ts(question.at) if question.at else parse_ts(now.timestamp() - 900)
    except ValueError:
        raise HTTPException(status_code=400, detail="at must be an ISO 8601 time")
    store.finish_traces()
    found = investigate(store, onset, now, _state["pilot"].repo)
    return redact(in_words(found)) if found else "Nothing changed around then, or no telemetry covers it."


@app.get("/incidents")
def list_incidents(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(authorization)
    return {"incidents": _state["responder"].desk.listing()}


class Feedback(BaseModel):
    verdict: str                    # confirmed | wrong | false_alarm
    sha: str | None = None          # the real culprit, when the verdict was wrong
    note: str = ""                  # what the next person should know
    by: str = ""


@app.post("/incidents/{incident_id}/feedback")
def give_feedback(incident_id: str, feedback: Feedback,
                  authorization: str | None = Header(default=None)) -> dict[str, Any]:
    """What the responder found. It changes how later incidents are ranked and detected."""
    _authorize(authorization)
    try:
        return _state["responder"].feedback(incident_id, feedback.verdict, feedback.sha, feedback.note, feedback.by)
    except KeyError:
        raise HTTPException(status_code=404, detail="no such incident")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class Acknowledgement(BaseModel):
    by: str
    assignee: str = ""


@app.post("/incidents/{incident_id}/ack")
def acknowledge(incident_id: str, ack: Acknowledgement,
                authorization: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(authorization)
    try:
        return _state["responder"].acknowledge(_incident(incident_id).id, ack.by, ack.assignee)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/incidents/{incident_id}/postmortem", response_class=PlainTextResponse)
def draft_postmortem(incident_id: str, authorization: str | None = Header(default=None)) -> str:
    _authorize(authorization)
    incident = _incident(incident_id)
    saved = Path(_state["config"].out_dir) / f"{incident.id}.json"
    return postmortem.render(incident, json.loads(saved.read_text(encoding="utf-8")) if saved.exists() else None)


@app.get("/incidents/{incident_id}/remediation")
def propose_remediation(incident_id: str, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    """What could be undone, for a person to approve or not. Does nothing."""
    _authorize(authorization)
    incident = _incident(incident_id)
    proposal = remediate.propose(incident, _state["pilot"].repo)
    return {"proposal": proposal.to_dict() if proposal else None, "pull_request": incident.pull_request or None,
            "enabled": _can_open_prs()}


class Approval(BaseModel):
    proposal_id: str
    approved_by: str


def _can_open_prs() -> bool:
    config = _state["config"]
    return bool(config.open_prs and config.approver_token and os.environ.get("GITHUB_TOKEN"))


_approving = threading.Lock()


@app.post("/incidents/{incident_id}/remediation")
def approve_remediation(incident_id: str, approval: Approval,
                        authorization: str | None = Header(default=None)) -> dict[str, Any]:
    """Open the pull request that was proposed. Takes the approver's token, not the webhook's."""
    config, desk = _state["config"], _state["responder"].desk
    if not _can_open_prs():
        raise HTTPException(status_code=409, detail="opening pull requests is off: it needs INCIDENTPILOT_OPEN_PRS=1, "
                                                    "INCIDENTPILOT_APPROVER_TOKEN and GITHUB_TOKEN")
    if not _same(_bearer(authorization), config.approver_token):
        metrics.add("incidentpilot_rejected_total", reason="token")
        raise HTTPException(status_code=401, detail="this needs the approver token")
    by = approval.approved_by.strip()[:100]
    if not by:
        raise HTTPException(status_code=400, detail="say who is approving it")
    incident = _incident(incident_id)
    with _approving:
        if incident.pull_request:
            return {"pull_request": incident.pull_request, "note": "already opened"}
        proposal = remediate.propose(incident, _state["pilot"].repo)
        if proposal is None or not _same(approval.proposal_id, proposal.id):
            raise HTTPException(status_code=409, detail="that is not the current proposal; read it again before approving")
        desk.audit(by, "approve revert", incident.id, proposal.title)
        try:
            link = remediate.open_revert(proposal, incident, Path(config.repo_path), config.base_branch, by,
                                         os.environ["GITHUB_TOKEN"], (config.git_name, config.git_email))
        except remediate.CannotRemediate as exc:
            desk.audit("incidentpilot", "revert failed", incident.id, str(exc))
            raise HTTPException(status_code=409, detail=str(exc))
        desk.remediated(incident.id, link, by)
        desk.audit("incidentpilot", "opened pull request", incident.id, link)
    return {"pull_request": link}


@app.get("/incidents/{incident_id}", response_class=PlainTextResponse)
def get_report(incident_id: str, authorization: str | None = Header(default=None)) -> str:
    _authorize(authorization)
    path = Path(_state["config"].out_dir) / f"{_incident(incident_id).id}.md"
    if not path.exists():
        raise HTTPException(status_code=404, detail="no report for that incident (yet)")
    return path.read_text(encoding="utf-8")
