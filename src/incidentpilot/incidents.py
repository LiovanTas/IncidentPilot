"""Incidents that stay alive: grouped, revised when the evidence changes, closed when it ends.

An outage is one incident however many alerts it raises. The desk decides what each alert or
detection means for what is already open:

  opened      nothing open explains it
  joined      a neighbouring service failing at the same time
  repeated    the same alert again
  resolved    every alert in the incident has cleared

and whether the current verdict still stands. A diagnosis can cost money, so it is only redone
when something material changed, at most MAX_DIAGNOSES times and not within COOLDOWN of the last.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from .feedback import learn
from .impact import dependents_of
from .models import Alert, IncidentResult, make_incident_id, parse_ts, utcnow
from .ranking import RankerWeights, shipped_weights

log = logging.getLogger("incidentpilot.incidents")

JOIN_WITHIN = timedelta(minutes=30)     # neighbours that fail this close together are one outage
SAME_SERVICE_WITHIN = timedelta(hours=2)    # since the incident last changed
REOPEN_WITHIN = timedelta(minutes=15)   # the same alert back this soon never really went away
ONSET_MOVED = timedelta(minutes=30)
MAX_DIAGNOSES = 3
COOLDOWN = timedelta(minutes=2)
KEEP = 500                              # incidents remembered

VERDICTS = ("confirmed", "wrong", "false_alarm")
_RANK = {"sev1": 0, "sev2": 1, "sev3": 2}


@dataclass
class Incident:
    id: str
    service: str                        # where the trouble is thought to start
    severity: str
    title: str
    started_at: str
    status: str = "open"                # open | resolved
    services: list[str] = field(default_factory=list)
    alerts: dict[str, dict] = field(default_factory=dict)       # fingerprint -> alert
    cleared: list[str] = field(default_factory=list)            # fingerprints no longer firing
    series: list[str] = field(default_factory=list)             # metric series that raised it
    timeline: list[dict[str, str]] = field(default_factory=list)
    diagnoses: int = 0
    diagnosed_at: str | None = None
    diagnosed_as: dict[str, Any] = field(default_factory=dict)  # what the last diagnosis was given
    verdict: dict[str, Any] | None = None
    candidates: list[dict] = field(default_factory=list)
    feedback: dict[str, Any] | None = None
    updated_at: str = ""

    def note(self, when: datetime, what: str) -> None:
        self.updated_at = when.isoformat()
        self.timeline.append({"at": self.updated_at, "what": what})
        del self.timeline[:-50]

    def summary(self) -> dict[str, Any]:
        verdict = self.verdict or {}
        return {k: getattr(self, k) for k in (
            "id", "status", "service", "severity", "title", "started_at", "services", "diagnoses",
            "updated_at", "timeline", "feedback")} | {
            "alerts": len(self.alerts),
            "verdict": {k: verdict.get(k) for k in (
                "offending_sha", "root_cause", "confidence", "needs_human", "source")} if verdict else None}

    def lead_alert(self) -> Alert:
        """The alert to diagnose: the suspect service's own, most severe first."""
        firing = [a for f, a in self.alerts.items() if f not in self.cleared] or list(self.alerts.values())
        own = [a for a in firing if a["service"] == self.service] or firing
        lead = min(own, key=lambda a: (_RANK.get(a["severity"], 3), a["started_at"]))
        alert = Alert(**{**lead, "started_at": parse_ts(lead["started_at"])})
        others = [s for s in self.services if s != alert.service]
        if others and "Also affected:" not in alert.description:
            alert.description = f"{alert.description} Also affected: {', '.join(others)}.".strip()
        return alert


class Desk:
    """Every incident, on disk, plus what has been learned from them. Thread-safe."""

    def __init__(self, path: Path, topology: dict, clock: Callable[[], datetime] = utcnow):
        self.path, self.topology, self.clock = Path(path), topology, clock
        self.incidents: dict[str, Incident] = {}
        self.weights: RankerWeights = shipped_weights()
        self.confirmed: frozenset[str] = frozenset()
        self._lock = threading.RLock()
        self._load()

    # --------------------------------------------------------------- persistence

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.incidents = {i["id"]: Incident(**i) for i in data["incidents"]}
            self.confirmed = frozenset(data.get("confirmed", []))
            learned = data.get("weights")
            if learned and set(learned) == set(shipped_weights().weights):
                self.weights = RankerWeights(learned, shipped_weights().lag_prior_h, "adjusted by feedback")
        except (ValueError, KeyError, TypeError) as exc:
            # Losing memory is bad; refusing to answer pages because of it would be worse.
            kept = self.path.with_suffix(".unreadable.json")
            os.replace(self.path, kept)
            self.incidents, self.confirmed = {}, frozenset()
            log.error("could not read %s (%s); starting fresh, the old file is %s", self.path, exc, kept)

    def _save(self) -> None:
        if len(self.incidents) > KEEP:
            for old in sorted(self.incidents.values(), key=lambda i: i.updated_at)[:-KEEP]:
                del self.incidents[old.id]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        partial = self.path.with_suffix(".tmp")
        partial.write_text(json.dumps({
            "incidents": [asdict(i) for i in self.incidents.values()],
            "confirmed": sorted(self.confirmed),
            "weights": self.weights.weights if self.weights.source != "shipped" else None,
        }), encoding="utf-8")
        os.replace(partial, self.path)

    # ------------------------------------------------------------------- alerts

    def receive(self, alert: Alert, series: list[str] | None = None,
                suspect: str | None = None) -> tuple[Incident, str]:
        """File an alert. `suspect` overrides which service the incident points at, when the
        caller has worked that out (the detector has); otherwise the service map decides."""
        with self._lock:
            now = self.clock()
            incident = self._matching(alert)
            if incident is None:
                incident = Incident(id=make_incident_id(alert), service=alert.service,
                                    severity=alert.severity, title=alert.title,
                                    started_at=alert.started_at.isoformat(), services=[alert.service])
                self.incidents[incident.id] = incident
                action = "opened"
                incident.note(now, f"Opened by {alert.source}: {alert.title}")
            elif alert.fingerprint in incident.alerts:
                action = "repeated"
                if incident.status == "resolved":
                    incident.status = "open"
                    incident.note(now, f"Reopened: {alert.title}")
            else:
                action = "joined"
                incident.note(now, f"{alert.service} joined: {alert.title}")
            incident.alerts[alert.fingerprint] = alert.to_dict()
            incident.cleared = [f for f in incident.cleared if f != alert.fingerprint]
            incident.series = sorted(set(incident.series) | set(series or []))
            if alert.service not in incident.services:
                incident.services.append(alert.service)
            self._reassess(incident, suspect, now)
            self._save()
            return incident, action

    def resolve(self, fingerprint: str) -> Incident | None:
        """One alert cleared. The incident ends when none are left firing."""
        with self._lock:
            for incident in self.incidents.values():
                if incident.status == "open" and fingerprint in incident.alerts:
                    if fingerprint not in incident.cleared:
                        incident.cleared.append(fingerprint)
                    if set(incident.cleared) >= set(incident.alerts):
                        incident.status = "resolved"
                        incident.note(self.clock(), "Resolved: every alert has cleared")
                    self._save()
                    return incident
        return None

    def _matching(self, alert: Alert) -> Incident | None:
        """The incident this alert belongs to, newest first."""
        now = self.clock()
        neighbours = self._neighbours(alert.service)
        for i in sorted(self.incidents.values(), key=lambda i: i.updated_at, reverse=True):
            if alert.fingerprint in i.alerts and (
                    i.status == "open" or now - parse_ts(i.updated_at) <= REOPEN_WITHIN):
                return i
            if i.status != "open":
                continue
            if alert.service in i.services and now - parse_ts(i.updated_at) <= SAME_SERVICE_WITHIN:
                return i
            if neighbours & set(i.services) \
                    and abs(parse_ts(i.started_at) - alert.started_at) <= JOIN_WITHIN:
                return i
        return None

    def _neighbours(self, service: str) -> set[str]:
        spec = self.topology.get("services", {}).get(service, {})
        return {service, *spec.get("depends_on", []), *dependents_of(service, self.topology)}

    def _reassess(self, incident: Incident, suspect: str | None, now: datetime) -> None:
        firing = [a for f, a in incident.alerts.items() if f not in incident.cleared]
        hit = {a["service"] for a in firing}
        services = self.topology.get("services", {})
        if suspect is None:
            # Failures travel from a dependency to its callers, so suspect the affected service
            # that depends on no other affected one.
            roots = [s for s in hit if not set(services.get(s, {}).get("depends_on", [])) & hit]
            first = {s: min(a["started_at"] for a in firing if a["service"] == s) for s in hit}
            suspect = min(roots or hit, key=lambda s: (first[s], s != incident.service, s))
        own = {f for f, a in incident.alerts.items() if a["service"] == incident.service}
        if own and own <= set(incident.cleared):
            # The suspect recovering before its callers is what a source does, not a reason to
            # start suspecting them.
            suspect = incident.service
        if suspect != incident.service:
            incident.note(now, f"Now pointing at {suspect}, not {incident.service}")
            incident.service = suspect
        lead = incident.lead_alert()
        incident.title, incident.started_at = lead.title, lead.started_at.isoformat()
        incident.severity = min((a["severity"] for a in firing), key=lambda s: _RANK.get(s, 3))

    # ---------------------------------------------------------------- diagnosis

    def due(self, incident_id: str) -> str | None:
        """Why this incident should be (re)diagnosed now, or None if its verdict stands."""
        with self._lock:
            i = self.incidents.get(incident_id)
            if i is None or i.status != "open" or i.feedback:
                return None
            if i.diagnosed_at is None:
                return "new incident" if i.diagnoses == 0 else None
            if i.diagnoses >= MAX_DIAGNOSES or self.clock() - parse_ts(i.diagnosed_at) < COOLDOWN:
                return None
            was = i.diagnosed_as
            if was["service"] != i.service:
                return f"the source now looks like {i.service}, not {was['service']}"
            if abs(parse_ts(was["started_at"]) - parse_ts(i.started_at)) > ONSET_MOVED:
                return "the start time moved"
            if _RANK.get(i.severity, 3) < _RANK.get(was["severity"], 3):
                return f"severity rose from {was['severity']} to {i.severity}"
            return None

    def begin_diagnosis(self, incident_id: str, reason: str) -> Alert | None:
        """Claim the diagnosis, so two alerts arriving together cannot both pay for one."""
        with self._lock:
            if self.due(incident_id) is None:
                return None
            i, now = self.incidents[incident_id], self.clock()
            i.diagnoses += 1
            i.diagnosed_at = now.isoformat()
            i.diagnosed_as = {"service": i.service, "started_at": i.started_at, "severity": i.severity}
            i.note(now, f"Investigating: {reason}")
            self._save()
            return i.lead_alert()

    def record(self, incident_id: str, result: IncidentResult) -> None:
        with self._lock:
            i = self.incidents.get(incident_id)
            if i is None:
                return
            before = (i.verdict or {}).get("offending_sha")
            i.verdict = result.diagnosis.to_dict()
            i.candidates = [{"sha": c.sha, "subject": c.subject, "score": c.score,
                             "features": c.features} for c in result.candidates]
            sha = i.verdict["offending_sha"]
            said = f"suspects {sha[:10]}" if sha else "no commit to blame"
            if i.diagnoses > 1:
                said = f"still {said}" if sha == before else f"changed its mind: {said}"
            i.note(self.clock(), f"Verdict: {said}, {i.verdict['confidence']:.0%} confident")
            self._save()

    # ----------------------------------------------------------------- feedback

    def give_feedback(self, incident_id: str, verdict: str, sha: str | None = None) -> dict[str, Any]:
        """What the responder found. `sha` is the real culprit when the verdict was wrong."""
        if verdict not in VERDICTS:
            raise ValueError(f"verdict must be one of {', '.join(VERDICTS)}")
        with self._lock:
            i = self.incidents.get(incident_id)
            if i is None:
                raise KeyError(incident_id)
            if i.feedback:
                raise ValueError("this incident already has feedback")
            culprit = None
            if verdict == "confirmed":
                culprit = (i.verdict or {}).get("offending_sha")
                if not culprit and i.verdict is None:
                    raise ValueError("there is no verdict to confirm yet")
            elif verdict == "wrong" and sha:
                culprit = sha.strip().lower()
            if culprit:
                culprit = self._full_sha(i, culprit)
            effects = []
            if culprit:
                learned = learn(self.weights, i.candidates, culprit)
                if learned is not self.weights:
                    self.weights = learned
                    effects.append("ranking weights adjusted")
                self.confirmed |= {culprit}
                effects.append(f"{culprit[:10]} remembered as a bad commit")
            i.feedback = {"verdict": verdict, "sha": culprit, "at": self.clock().isoformat()}
            i.note(self.clock(), f"Responder: {verdict.replace('_', ' ')}"
                                 + (f", caused by {culprit[:10]}" if culprit else ""))
            self._save()
            return {"incident_id": i.id, "effects": effects, "series": list(i.series)
                    if verdict == "false_alarm" else []}

    @staticmethod
    def _full_sha(incident: Incident, sha: str) -> str:
        """Expand a short hash against the shortlist. Anything else must be a full one."""
        if not (7 <= len(sha) <= 40 and all(c in "0123456789abcdef" for c in sha)):
            raise ValueError("sha must be 7 to 40 hexadecimal characters")
        known = [c["sha"] for c in incident.candidates if c["sha"].startswith(sha)]
        if len(known) == 1:
            return known[0]
        if len(sha) != 40:
            raise ValueError("that commit was not on the shortlist; give its full 40-character hash")
        return sha

    def listing(self) -> list[dict[str, Any]]:
        with self._lock:
            return [i.summary() for i in sorted(self.incidents.values(),
                                                key=lambda i: i.updated_at, reverse=True)]
