"""The running service: metrics and alerts in, incidents kept up to date.

Ties the detector (`detect.py`), the incident desk (`incidents.py`) and the diagnosis pipeline
together. Nothing here decides anything about a cause; it decides when to look and when to look
again.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable

from .detect import Detection, Shift, Watcher
from .incidents import Desk
from .ingest import normalize, resolved_fingerprints
from .models import IncidentResult, parse_ts, utcnow
from .pipeline import AgentConfigError, IncidentPilot

log = logging.getLogger("incidentpilot.live")

Sample = tuple[str, str, datetime, float]       # service, metric, when, value


class Responder:
    def __init__(self, pilot: IncidentPilot, desk: Desk, watcher: Watcher,
                 clock: Callable[[], datetime] = utcnow, agent_runs_per_hour: int = 20,
                 publish: bool = True):
        self.pilot, self.desk, self.watcher, self.clock = pilot, desk, watcher, clock
        self.agent_runs_per_hour, self.publish = agent_runs_per_hour, publish
        self._agent_runs: deque[datetime] = deque()
        self._raised: dict[str, tuple[str, str]] = {}   # service -> (fingerprint, what was said)
        self._lock = threading.Lock()

    # ------------------------------------------------------------------- inputs

    def on_payload(self, payload: dict[str, Any]) -> list[tuple[dict[str, Any], str]]:
        """A webhook body. Returns each incident touched and what happened to it."""
        out = []
        for alert in normalize(payload):
            incident, action = self.desk.receive(alert)
            out.append((incident.summary(), action))
        for fingerprint in resolved_fingerprints(payload):
            incident = self.desk.resolve(fingerprint)
            if incident:
                out.append((incident.summary(), "resolved" if incident.status == "resolved" else "cleared"))
        return out

    def on_samples(self, samples: Iterable[Sample]) -> list[Shift]:
        """Metric samples. Opens, updates and closes incidents as the detector sees fit."""
        declared = self.watcher.ingest(list(samples))
        self._sync()
        return declared

    def _sync(self) -> None:
        with self._lock:
            detections = self.watcher.detections()
            failing = {name: d for d in detections for name in d.services}
            for service in [s for s in self._raised if s not in failing]:
                self.desk.resolve(self._raised.pop(service)[0])
            for detection in detections:
                for service in detection.services:      # the suspect first, so it opens the incident
                    self._raise(detection, service)

    def _raise(self, detection: Detection, service: str) -> None:
        """Tell the desk about a failing service, once, and again only if the picture changed."""
        said = json.dumps([detection.service, sorted(s for s in detection.series
                                                     if s.startswith(f"{service}/"))])
        known = self._raised.get(service)
        if known and known[1] == said:
            return
        alert = detection.to_alert(self.clock(), service)
        if known:
            alert.fingerprint = known[0]                # same outage, better described
        self.desk.receive(alert, series=[n for n in detection.series if n.startswith(f"{service}/")],
                          suspect=detection.service)
        self._raised[service] = (alert.fingerprint, said)

    # ---------------------------------------------------------------- diagnosis

    def due(self) -> list[tuple[str, str]]:
        """(incident id, reason) for everything that should be looked at now."""
        out = []
        for incident_id in list(self.desk.incidents):
            reason = self.desk.due(incident_id)
            if reason:
                out.append((incident_id, reason))
        return out

    def diagnose(self, incident_id: str, reason: str,
                 on_event: Callable[[dict[str, Any]], None] | None = None) -> IncidentResult | None:
        alert = self.desk.begin_diagnosis(incident_id, reason)
        if alert is None:
            return None
        self.pilot.weights, self.pilot.confirmed = self.desk.weights, self.desk.confirmed
        previous = (self.desk.incidents[incident_id].verdict or {}).get("offending_sha")
        first = self.desk.incidents[incident_id].verdict is None
        use_agent = self._may_run_agent()
        try:
            result = self.pilot.handle(alert, use_agent=use_agent, on_event=on_event,
                                       incident_id=incident_id)
        except AgentConfigError as exc:
            # A bad key must not mean silence at 3am. The ranker's verdict says what it is.
            log.error("the agent cannot run, using the ranker alone: %s", exc)
            result = self.pilot.handle(alert, use_agent=False, on_event=on_event,
                                       incident_id=incident_id)
        self.desk.record(incident_id, result)
        if self.publish:
            # Announce a new verdict or a changed one; a repeat only refreshes the report.
            changed = first or result.diagnosis.offending_sha != previous
            self.pilot.publish(result, announce=changed)
        return result

    def diagnose_due(self) -> int:
        done = 0
        for incident_id, reason in self.due():
            try:
                done += self.diagnose(incident_id, reason) is not None
            except Exception:
                log.exception("diagnosis failed for %s", incident_id)
        return done

    def _may_run_agent(self) -> bool:
        """The detector opens incidents by itself, so what that can spend per hour is capped."""
        if not self.pilot.config.has_anthropic_key or self.agent_runs_per_hour <= 0:
            return False
        with self._lock:
            now = self.clock()
            while self._agent_runs and now - self._agent_runs[0] > timedelta(hours=1):
                self._agent_runs.popleft()
            if len(self._agent_runs) >= self.agent_runs_per_hour:
                log.warning("agent budget of %d runs an hour is used up; ranking only",
                            self.agent_runs_per_hour)
                return False
            self._agent_runs.append(now)
            return True

    # ----------------------------------------------------------------- feedback

    def feedback(self, incident_id: str, verdict: str, sha: str | None = None) -> dict[str, Any]:
        outcome = self.desk.give_feedback(incident_id, verdict, sha)
        quieter = self.watcher.false_alarm(outcome.pop("series"))
        if quieter:
            outcome["effects"].append(f"less sensitive: {', '.join(quieter)}")
        return outcome


# ------------------------------------------------------------------------ sources


def parse_samples(rows: list[dict[str, Any]], now: datetime | None = None) -> list[Sample]:
    """Validate pushed samples. A timestamp from the future would make every honest sample after
    it look late, so those are refused."""
    out = []
    for i, row in enumerate(rows):
        try:
            when = parse_ts(row["at"]) if row.get("at") is not None else (now or utcnow())
            sample = (str(row["service"]), str(row["metric"]), when, float(row["value"]))
        except (KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
            raise ValueError(f"sample {i}: needs service, metric and a numeric value "
                             f"({type(exc).__name__}: {exc})") from exc
        if now is not None and when > now + timedelta(minutes=5):
            raise ValueError(f"sample {i}: timestamp is in the future")
        out.append(sample)
    out.sort(key=lambda s: s[2])
    return out


class Prometheus:
    """Pulls instant values, and on start enough history to already know what normal looks like.

    `queries` maps a metric name to PromQL returning one series per service, each carrying a
    `service` label:  {"error_rate": "sum by (service) (rate(http_errors[5m])) / ..."}
    """

    HISTORY = timedelta(days=7)         # 10,080 points a series, inside Prometheus's 11,000 limit

    def __init__(self, url: str, queries: dict[str, str], get: Callable[..., Any] | None = None):
        import httpx

        self.url, self.queries = url.rstrip("/"), queries
        self._get = get or (lambda path, params: httpx.get(self.url + path, params=params, timeout=30.0))

    @classmethod
    def from_file(cls, url: str, path: Path) -> "Prometheus":
        queries = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(queries, dict) or not queries:
            raise ValueError(f"{path} must map metric names to PromQL")
        return cls(url, {str(k): str(v) for k, v in queries.items()})

    def _fetch(self, path: str, metric: str, **params: Any) -> list[Sample]:
        response = self._get(path, {"query": self.queries[metric], **params})
        response.raise_for_status()
        out = []
        for series in response.json().get("data", {}).get("result", []):
            service = series.get("metric", {}).get("service")
            if service:
                points = series["values"] if "values" in series else [series["value"]]
                out += [(service, metric, parse_ts(float(at)), float(value)) for at, value in points]
        return out

    def now(self) -> list[Sample]:
        return [s for metric in self.queries for s in self._fetch("/api/v1/query", metric)]

    def history(self, until: datetime) -> list[Sample]:
        rows = [s for metric in self.queries for s in self._fetch(
            "/api/v1/query_range", metric, start=(until - self.HISTORY).timestamp(),
            end=until.timestamp(), step=60)]
        return sorted(rows, key=lambda s: s[2])


def run_forever(responder: Responder, stop: threading.Event, source: Prometheus | None = None,
                interval: float = 60.0) -> None:
    """Poll, detect, and look again at incidents whose evidence changed, until told to stop."""
    if source:
        try:
            # Learning from history must not page anybody about last Tuesday.
            responder.watcher.ingest(source.history(responder.clock()))
            log.info("learned normal from %d series", len(responder.watcher.series))
        except Exception as exc:
            log.warning("no history from Prometheus (%s); learning from now on", exc)
    while not stop.is_set():
        started = time.monotonic()
        try:
            if source:
                responder.on_samples(source.now())
            responder.diagnose_due()
        except Exception:
            log.exception("watch cycle failed; trying again next time")
        stop.wait(max(1.0, (interval if source else 30.0) - (time.monotonic() - started)))
