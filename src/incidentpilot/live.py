"""The running service: telemetry, changes and alerts in, incidents kept up to date.

Ties the detector (`detect.py`), the incident desk (`incidents.py`), the store and the diagnosis
pipeline together. Nothing here decides anything about a cause; it decides when to look, when to
look again and who to tell.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from . import memory, slo
from .changes import ChangeEvent
from .detect import Detection, Shift, Watcher
from .incidents import Desk, Incident, blame
from .ingest import normalize, resolved_fingerprints
from .models import Alert, IncidentResult, parse_ts, utcnow
from .paging import Pager, waited_too_long
from .pipeline import AgentConfigError, IncidentPilot
from .selfmetrics import metrics
from .store import MINUTE, Store
from .traces import Span, merge_topology

log = logging.getLogger("incidentpilot.live")

Sample = tuple[str, str, datetime, float]       # service, metric, when, value

SETTLE = 120.0                  # traces and logs of a minute count once it is this old, in seconds
REMEMBER = timedelta(days=2)    # history the detector relearns from after a restart
SILENT_FOR = 6 * 60.0           # a steady service quiet for this long, in seconds, has a problem
RETIRED_AFTER = 6 * 3600.0      # and one quiet for this long has been switched off
FAST_CLOCK = 300.0              # seconds ahead of us that a sender's clock may be
REMAP = 600.0                   # seconds between looks at who calls whom


class Responder:
    def __init__(self, pilot: IncidentPilot, desk: Desk, watcher: Watcher,
                 clock: Callable[[], datetime] = utcnow, agent_runs_per_hour: int = 20,
                 publish: bool = True, store: Store | None = None, pager: Pager | None = None,
                 escalate_after: dict[str, float] | None = None, say: Callable[[str], None] | None = None,
                 retention_days: float = 15.0, raw_days: float = 3.0):
        self.pilot, self.desk, self.watcher, self.clock = pilot, desk, watcher, clock
        self.agent_runs_per_hour, self.publish = agent_runs_per_hour, publish
        self.store, self.pager = store, pager or Pager()
        self.escalate_after, self.say = escalate_after or {}, say
        self.retention_days, self.raw_days = retention_days, raw_days
        self._agent_runs: deque[datetime] = deque()
        self._raised: dict[str, tuple[str, str]] = {}   # service -> (fingerprint, what was said)
        self._burning: dict[str, str] = {}              # service -> severity already alerted at
        self._silent: dict[str, float] = {}             # service -> when it was last heard from
        self._derived_to: float | None = None
        self._pruned = self._mapped = 0.0
        self._fast: set[str] = set()                    # senders already warned about
        self._lock = threading.Lock()
        self._ticking = threading.Lock()
        pilot.recall = lambda alert, query, leave_out: memory.recall(
            list(desk.incidents.values()), alert, query, leave_out)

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
                self._page("resolve", incident)
        for _, action in out:
            metrics.add("incidentpilot_alerts_total", action=action)
        return out

    def _timely(self, rows: Iterable[Any], at: Callable[[Any], tuple[str, float]]) -> list[Any]:
        """Without anything dated in the future. One sender with a fast clock would make every honest
        report that follows look late, and the detector would ignore them until the clock caught up."""
        rows, limit = list(rows), self.clock().timestamp() + FAST_CLOCK
        kept = [r for r in rows if at(r)[1] <= limit]
        if len(kept) < len(rows):
            metrics.add("incidentpilot_rejected_total", len(rows) - len(kept), reason="future")
            for service in {at(r)[0] for r in rows if at(r)[1] > limit} - self._fast:
                self._fast.add(service)
                log.warning("ignoring telemetry from %s dated in the future: its clock is wrong", service)
        return kept

    def on_samples(self, samples: Iterable[Sample]) -> list[Shift]:
        """Metric samples. Opens, updates and closes incidents as the detector sees fit."""
        samples = self._timely(samples, lambda s: (s[0], s[2].timestamp()))
        if self.store:
            self.store.add_metrics(samples)
        metrics.add("incidentpilot_samples_total", len(samples))
        return self._watch(samples)

    def on_logs(self, lines: Iterable[tuple[str, float, str, str | None, str]]) -> int:
        lines = self._timely(lines, lambda r: (r[0], r[1]))
        if self.store:
            self.store.add_logs(lines)
        metrics.add("incidentpilot_log_lines_total", len(lines))
        return len(lines)

    def on_spans(self, spans: list[Span]) -> int:
        spans = self._timely(spans, lambda s: (s.service, s.start))
        if self.store:
            self.store.add_spans(spans)
        metrics.add("incidentpilot_spans_total", len(spans))
        return len(spans)

    def on_changes(self, changes: list[ChangeEvent]) -> int:
        for change in changes:
            if self.store:
                self.store.add_change(change)
            metrics.add("incidentpilot_changes_total", kind=change.kind)
        return len(changes)

    # ----------------------------------------------------------------- noticing

    def _watch(self, samples: list[Sample]) -> list[Shift]:
        declared = self.watcher.ingest(samples)
        for action, incident in self._sync():
            self._page(action, incident)
        return declared

    def _sync(self) -> list[tuple[str, Incident]]:
        """Bring the desk in line with the detector. Returns who to page about, which is done
        after letting go of the lock."""
        out = []
        with self._lock:
            detections = self.watcher.detections()
            failing = {name: d for d in detections for name in d.services}
            for service in [s for s in self._raised if s not in failing]:
                ended = self.desk.resolve(self._raised.pop(service)[0])
                if ended:
                    out.append(("resolve", ended))
            for detection in detections:
                for service in detection.services:      # the suspect first, so it opens the incident
                    incident = self._raise(detection, service)
                    if incident:
                        out.append(("trigger", incident))
        return out

    def _raise(self, detection: Detection, service: str) -> Incident | None:
        """Tell the desk about a failing service, once, and again only if the picture changed."""
        said = json.dumps([detection.service, sorted(s for s in detection.series
                                                     if s.startswith(f"{service}/"))])
        known = self._raised.get(service)
        if known and known[1] == said:
            return None
        alert = detection.to_alert(self.clock(), service)
        if known:
            alert.fingerprint = known[0]                # same outage, better described
        incident, action = self.desk.receive(
            alert, series=[n for n in detection.series if n.startswith(f"{service}/")], suspect=detection.service)
        metrics.add("incidentpilot_alerts_total", action=action)
        self._raised[service] = (alert.fingerprint, said)
        return incident

    def tick(self) -> None:
        """Once a minute: watch what traces and logs add up to, check error budgets, tidy up."""
        if not self.store or not self._ticking.acquire(blocking=False):
            return
        try:
            now = self.clock().timestamp()
            self.store.finish_traces()
            self._update_map(now)
            end = (now - SETTLE) // MINUTE * MINUTE
            start = self._derived_to if self._derived_to is not None else end - 10 * MINUTE
            if end > start:
                derived = self.store.derived_metrics(start, end)
                self._derived_to = end
                if derived:
                    self.store.add_metrics(derived)
                    self._watch(derived)
            self._check_silence(now)
            self._check_budgets(now)
            if now - self._pruned > 3600:
                self.store.prune(now, self.retention_days, self.raw_days)
                self._pruned = now
        finally:
            self._ticking.release()

    def _update_map(self, now: float) -> None:
        """What was written down about the services, plus every call seen in the last day. Without it,
        one outage of a team that never wrote a map would open an incident for each service it hit."""
        if now - self._mapped < REMAP:
            return
        self._mapped = now
        self.watcher.topology = self.desk.topology = merge_topology(
            self.pilot.topology, self.store.dependencies(now - 86400, now))

    def _check_silence(self, now: float) -> None:
        """A crashed service sends no bad numbers; it sends none."""
        heard = self.store.heard(now - 3600, now)
        for service, last in list(self._silent.items()):
            if heard.get(service, (0, 0.0, 0.0))[2] > last or now - last > RETIRED_AFTER:
                del self._silent[service]
                ended = self.desk.resolve(f"silent-{service}")
                if ended:
                    self._page("resolve", ended)
        steady = {s: last for s, (n, first, last) in heard.items() if n >= 30 and n >= 0.8 * ((last - first) / MINUTE + 1)}
        gone = {s: last for s, last in steady.items() if now - last > SILENT_FOR}
        metrics.set("incidentpilot_silent_services", len(gone))
        if len(gone) > len(steady) / 2:
            log.warning("%d of %d services went quiet together: is telemetry still arriving?", len(gone), len(steady))
            return
        for service, last in gone.items():
            if service in self._silent:
                continue
            self._silent[service] = last
            since = datetime.fromtimestamp(last + MINUTE, tz=timezone.utc)
            incident, action = self.desk.receive(Alert(
                fingerprint=f"silent-{service}", source="incidentpilot-silence", service=service, severity="sev2",
                title=f"{service} stopped sending telemetry",
                description=f"It reported every minute until {since:%H:%M} UTC and nothing since, while other services "
                            "still do. It may be down.",
                started_at=since, labels={"detected_by": "incidentpilot"}, metrics={"onset_range_minutes": 2.0}))
            metrics.add("incidentpilot_alerts_total", action=action)
            self._page("trigger", incident)

    def _check_budgets(self, now: float) -> None:
        burns = {b.service: b for b in slo.burning(self.store, self.pilot.topology, now)}
        for service in [s for s in self._burning if s not in burns]:
            del self._burning[service]
            ended = self.desk.resolve(f"slo-{service}")
            if ended:
                self._page("resolve", ended)
        for service, burn in burns.items():
            if self._burning.get(service) != burn.rule.severity:
                self._burning[service] = burn.rule.severity
                incident, action = self.desk.receive(slo.to_alert(burn, now))
                metrics.add("incidentpilot_alerts_total", action=action)
                self._page("trigger", incident)

    def learn(self) -> None:
        """After a restart: relearn normal from the store, and pick up incidents that were open."""
        if not self.store:
            return
        now = self.clock().timestamp()
        self._update_map(now)
        rows = [(s, m, datetime.fromtimestamp(t, tz=timezone.utc), v) for s in self.store.services()
                for m in self.store.metrics(s)
                for t, v in zip(*self.store.series(s, m, now - REMEMBER.total_seconds(), now))]
        rows.sort(key=lambda r: r[2])
        self.watcher.ingest(rows)
        if self.watcher.series:
            log.info("relearned normal for %d series from the store", len(self.watcher.series))
            self.adopt()

    def adopt(self) -> None:
        """Incidents opened before a restart are ours to close."""
        failing = {name for d in self.watcher.detections() for name in d.services}
        for incident in list(self.desk.incidents.values()):
            for fingerprint, alert in list(incident.alerts.items()):
                if incident.status != "open" or fingerprint in incident.cleared:
                    continue
                if alert["source"] == "incidentpilot-slo":
                    self._burning[alert["service"]] = alert["severity"]
                elif alert["source"] == "incidentpilot-silence":
                    self._silent[alert["service"]] = parse_ts(alert["started_at"]).timestamp() - MINUTE
                elif alert["source"] == "incidentpilot-watch":
                    if alert["service"] in failing:
                        self._raised[alert["service"]] = (fingerprint, "")
                    else:
                        self.desk.resolve(fingerprint)
                        self._page("resolve", incident)

    # ----------------------------------------------------------------- telling

    def _page(self, action: str, incident: Incident) -> None:
        if action == "trigger" and incident.paged or action == "resolve" and incident.status != "resolved":
            return
        if self.pager.send(action, incident):
            self.desk.mark_paged(incident.id, action != "resolve")

    def escalate_due(self) -> int:
        """Tell people again about incidents nobody has acknowledged."""
        done = 0
        for incident in list(self.desk.incidents.values()):
            if not waited_too_long(incident, self.escalate_after, self.clock()):
                continue
            self.desk.escalate(incident.id)
            done += 1
            self.pager.send("trigger", incident)
            if self.say:
                try:
                    self.say(f"{incident.id} ({incident.severity}, {incident.service}) has not been acknowledged: "
                             f"{incident.title}")
                except Exception as exc:
                    log.error("could not send the reminder for %s (%s)", incident.id, type(exc).__name__)
        return done

    def acknowledge(self, incident_id: str, by: str, assignee: str = "") -> dict[str, Any]:
        incident = self.desk.acknowledge(incident_id, by, assignee)
        self._page("acknowledge", incident)
        return incident.summary()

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
        failed = "stopped"
        try:
            result = self._diagnose(incident_id, alert, on_event)
            failed = ""
            return result
        except Exception as exc:
            failed = type(exc).__name__
            raise
        finally:
            self.desk.end_diagnosis(incident_id, failed)

    def _diagnose(self, incident_id: str, alert: Alert,
                  on_event: Callable[[dict[str, Any]], None] | None) -> IncidentResult:
        self.pilot.weights, self.pilot.confirmed = self.desk.weights, self.desk.confirmed
        previous = self.desk.incidents[incident_id].verdict
        use_agent = self._may_run_agent()
        started = time.monotonic()
        if self.store:
            self.store.finish_traces()
        try:
            result = self.pilot.handle(alert, use_agent=use_agent, on_event=on_event,
                                       incident_id=incident_id, now=self.clock())
        except AgentConfigError as exc:
            # A bad key must not mean silence at 3am. The ranker's verdict says what it is.
            log.error("the agent cannot run, using the ranker alone: %s", exc)
            result = self.pilot.handle(alert, use_agent=False, on_event=on_event,
                                       incident_id=incident_id, now=self.clock())
        self.desk.record(incident_id, result)
        metrics.time("incidentpilot_diagnosis_seconds", time.monotonic() - started)
        metrics.add("incidentpilot_diagnoses_total", source=result.diagnosis.source,
                    cause=result.diagnosis.cause or "code")
        for kind, n in result.usage.items():
            if kind.endswith("tokens"):
                metrics.add("incidentpilot_model_tokens_total", n, type=kind)
        if self.publish:
            # Announce a new verdict or a changed one; a repeat only refreshes the report.
            changed = previous is None or blame(result.diagnosis.to_dict()) != blame(previous)
            self.pilot.publish(result, announce=changed)
        return result

    def diagnose_due(self) -> int:
        done = 0
        for incident_id, reason in self.due():
            try:
                done += self.diagnose(incident_id, reason) is not None
            except Exception:
                metrics.add("incidentpilot_diagnosis_failures_total")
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

    def feedback(self, incident_id: str, verdict: str, sha: str | None = None, note: str = "",
                 by: str = "") -> dict[str, Any]:
        outcome = self.desk.give_feedback(incident_id, verdict, sha, note, by)
        metrics.add("incidentpilot_feedback_total", verdict=verdict)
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


def parse_logs(rows: list[dict[str, Any]], now: datetime) -> list[tuple[str, float, str, str | None, str]]:
    """Validate pushed log lines: {"service", "message", "at"?, "level"?, "trace_id"?}."""
    out = []
    for i, row in enumerate(rows):
        try:
            when = parse_ts(row["at"]) if row.get("at") is not None else now
            line = (str(row["service"]), when.timestamp(), str(row["message"]),
                    str(row["level"]) if row.get("level") else None, str(row.get("trace_id") or ""))
        except (KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
            raise ValueError(f"log {i}: needs service and message ({type(exc).__name__}: {exc})") from exc
        if when > now + timedelta(minutes=5):
            raise ValueError(f"log {i}: timestamp is in the future")
        out.append(line)
    return out


def _getter(base: str) -> Callable[[str, dict], Any]:
    import httpx

    return lambda path, params: httpx.get(base + path, params=params, timeout=30.0)


class Prometheus:
    """Pulls instant values, and on start enough history to already know what normal looks like.

    `queries` maps a metric name to PromQL returning one series per service, each carrying a
    `service` label:  {"error_rate": "sum by (service) (rate(http_errors[5m])) / ..."}
    """

    HISTORY = timedelta(days=7)         # 10,080 points a series, inside Prometheus's 11,000 limit

    def __init__(self, url: str, queries: dict[str, str], get: Callable[..., Any] | None = None):
        self.url, self.queries = url.rstrip("/"), queries
        self._get = get or _getter(self.url)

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


class Loki:
    """Pulls log lines as they arrive. The stream label named `label` says whose they are."""

    PAGE, PAGES = 5000, 20

    def __init__(self, url: str, query: str, label: str = "service", get: Callable[..., Any] | None = None):
        self.query, self.label = query, label
        self._get = get or _getter(url.rstrip("/"))
        self._next: int | None = None           # nanoseconds: where the last pull stopped

    def pull(self, now: datetime) -> list[tuple[str, float, str, str | None, str]]:
        # Lines reach Loki a little late, so the most recent seconds are left for next time.
        end = int((now.timestamp() - 10) * 1e9)
        start = self._next if self._next is not None else end - 60 * 10 ** 9
        out = []
        for _ in range(self.PAGES):
            response = self._get("/loki/api/v1/query_range", {
                "query": self.query, "start": start, "end": end, "limit": self.PAGE, "direction": "forward"})
            response.raise_for_status()
            rows, last = 0, start
            for stream in response.json().get("data", {}).get("result", []):
                labels = stream.get("stream", {})
                service = labels.get(self.label) or labels.get("service_name") or labels.get("app") or "unknown"
                for at, line, *_ in stream.get("values", []):
                    rows, last = rows + 1, max(last, int(at))
                    out.append((service, int(at) / 1e9, line, labels.get("level") or labels.get("detected_level"), ""))
            if rows < self.PAGE:
                break
            start = last + 1
        else:
            log.warning("more than %d log lines since the last pull; some were skipped", self.PAGE * self.PAGES)
        self._next = end
        return out


def run_forever(responder: Responder, stop: threading.Event, source: Prometheus | None = None,
                interval: float = 60.0, loki: Loki | None = None) -> None:
    """Poll, detect, and look again at incidents whose evidence changed, until told to stop."""
    try:
        responder.learn()
    except Exception:
        log.exception("could not relearn from the store; learning from now on")
    if source:
        try:
            # Learning from history must not page anybody about last Tuesday.
            responder.watcher.ingest(source.history(responder.clock()))
            log.info("learned normal from %d series", len(responder.watcher.series))
        except Exception as exc:
            log.warning("no history from Prometheus (%s); learning from now on", exc)

    def step(name: str, run: Callable[[], Any]) -> None:
        """One source being down must not stop the others."""
        try:
            run()
        except Exception:
            metrics.add("incidentpilot_watch_failures_total", step=name)
            log.exception("%s failed; trying again next time", name)

    while not stop.is_set():
        started = time.monotonic()
        if source:
            step("prometheus", lambda: responder.on_samples(source.now()))
        if loki:
            step("loki", lambda: responder.on_logs(loki.pull(responder.clock())))
        step("tick", responder.tick)
        step("diagnosis", responder.diagnose_due)
        step("escalation", responder.escalate_due)
        metrics.set("incidentpilot_last_cycle_timestamp_seconds", time.time())
        metrics.set("incidentpilot_series_watched", len(responder.watcher.series))
        metrics.set("incidentpilot_open_incidents",
                    sum(i.status == "open" for i in list(responder.desk.incidents.values())))
        stop.wait(max(1.0, (interval if source or loki else 30.0) - (time.monotonic() - started)))
