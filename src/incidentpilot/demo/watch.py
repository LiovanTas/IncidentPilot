"""The watch: services running normally until somebody breaks one, live on the page.

The telemetry is simulated (`simulate.py`), and so is the clock: one simulated minute passes per
second. Everything that reacts to it is the real thing: the detector, the incident desk, and the
ranker reading the git history of the synthetic monorepo. No model is called, so it costs nothing.

Each fault stands in for a benchmark incident, and is broken in the simulated telemetry of the
service that incident hit, on the day the culprit landed. The page shows the known answer
afterwards whether or not the ranker agreed with it.
"""

from __future__ import annotations

import json
import logging
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator

from ..detect import Watcher
from ..incidents import Desk, Incident
from ..live import Responder
from ..models import parse_ts
from ..simulate import METRICS, Fault, StaticRule, World
from .runs import Run
from .scenarios import SUITE_FILES
from .workspace import Pilots, ensure_demo_repo

log = logging.getLogger("incidentpilot.demo")

MINUTE = timedelta(minutes=1)
LEARN = 1440                    # simulated minutes of normal life before the page starts
LEAD_IN = 10                    # minutes of quiet before the benchmark incident's own start time
LONGEST = 8 * 60                # simulated minutes a watch may run
ABANDONED = 30.0                # real seconds without anybody reading the stream
SEED = 41                       # fixed, so a rehearsal looks like the real thing


@dataclass(frozen=True)
class WatchFault:
    id: str
    title: str
    hook: str
    incident: str               # the benchmark incident it stands in for
    metric: str
    factor: float
    ramp_minutes: float = 0.0


FAULTS = (
    WatchFault("inventory", "Inventory starts failing",
               "One service fails and three others follow. Which one is the source?",
               "INC-08", "error_rate", 12.0),
    WatchFault("cart", "Cart slows down",
               "Nothing returns an error. Pages just take longer.",
               "INC-02", "latency_p99_ms", 8.0),
    WatchFault("payments", "Payments queue creeps up",
               "No sudden jump: a queue that grows for three quarters of an hour.",
               "INC-04", "queue_depth", 8.0, ramp_minutes=45.0),
    WatchFault("provider", "Payment provider goes down",
               "The cause is outside the code, so no commit deserves the blame.",
               "NEG-01", "error_rate", 15.0),
)


@lru_cache(maxsize=1)
def _records() -> dict[str, dict]:
    return {r["incident_id"]: r for suite in ("synthetic", "negative")
            for r in json.loads(SUITE_FILES[suite].read_text(encoding="utf-8"))}


def listing() -> list[dict[str, Any]]:
    return [{"id": f.id, "title": f.title, "hook": f.hook, "metric": f.metric,
             "incident": f.incident, "service": _records()[f.incident]["alert"]["service"]}
            for f in FAULTS if f.incident in _records()]


class Watch:
    """One session. A thread moves the clock; the page breaks and fixes things."""

    def __init__(self, fault: WatchFault, pilots: Pilots, speed: float = 1.0):
        self.spec, self.pilots, self.speed = fault, pilots, speed
        self.record = _records()[fault.incident]
        self.service = self.record["alert"]["service"]
        self.now: datetime = parse_ts(self.record["alert"]["started_at"]) - (LEARN + LEAD_IN) * MINUTE
        self.run = Run(None, "watch", speed)
        self.id = self.run.id
        self.fault: Fault | None = None
        self.stopped = threading.Event()
        self._wanted: str | None = None         # what the page asked for, done on the next minute
        self._seen = time.monotonic()
        self._reported: dict[str, int] = {}     # incident id -> timeline entries already sent
        self._announced = False                 # the broken service has an incident
        self._shortlist: list[str] = []

    # ---------------------------------------------------------------- the page

    def ask(self, action: str) -> None:
        if action == "break" and self.fault is not None:
            raise ValueError("it is already broken")
        if action == "fix" and self.fault is None:
            raise ValueError("nothing is broken")
        self._wanted = action

    def events(self) -> Iterator[str]:
        for frame in self.run.stream(heartbeat=5.0):
            self._seen = time.monotonic()
            yield frame

    # --------------------------------------------------------------- the clock

    def play(self) -> None:
        try:
            self._play()
        except Exception as exc:        # surface it on the page rather than freezing the clock
            log.exception("the watch failed")
            self._push("error", message=f"{type(exc).__name__}: {exc}")
        finally:
            if not self.run.finished:       # replaced or abandoned: let any reader go
                self._push("error", message="This watch was stopped, probably because another one "
                                            "started. Only one runs at a time.")

    def _push(self, kind: str, **body: Any) -> None:
        self.run.push({"type": kind, "now": self.now.isoformat(), **body})

    def _play(self) -> None:
        ensure_demo_repo()
        pilot = self.pilots.get("demo")
        world = World(pilot.topology, SEED)
        watcher, rule = Watcher(pilot.topology), StaticRule()
        self._push("start", services=world.services, metrics=list(METRICS), speed=self.speed)
        for i in range(LEARN):
            if self.stopped.is_set():
                return
            if i % 60 == 0:
                self._push("learning", done=i, of=LEARN)
            watcher.ingest(world.minute(self.now))
            self.now += MINUTE

        with tempfile.TemporaryDirectory(prefix="incidentpilot-watch-") as scratch:
            desk = Desk(Path(scratch) / "incidents.json", pilot.topology, lambda: self.now)
            responder = Responder(pilot, desk, watcher, lambda: self.now, agent_runs_per_hour=0,
                                  publish=False)
            quiet = 0
            for _ in range(LONGEST):
                if self.stopped.is_set() or time.monotonic() - self._seen > ABANDONED:
                    return
                self._act(world)
                samples = world.minute(self.now)
                self._check_rule(rule.ingest(samples))
                responder.on_samples(samples)
                self._report(desk, watcher)
                for incident_id, reason in responder.due():
                    responder.diagnose(incident_id, reason, on_event=self._forward(desk, incident_id))
                self._report(desk, watcher)
                self._tick(samples, watcher)
                if self.fault and self.fault.lasts_minutes < 1e9:
                    calm = not any(i.status == "open" and self.service in i.services
                                   for i in desk.incidents.values())
                    quiet = quiet + 1 if calm else 0
                    if quiet >= (3 if self._announced else 10):
                        break
                self.now += MINUTE
                self.stopped.wait(1.0 / self.speed)
        self._answer()
        self._push("end")

    def _act(self, world: World) -> None:
        wanted, self._wanted = self._wanted, None
        if wanted == "break" and self.fault is None:
            self.fault = Fault(self.service, self.now, self.spec.metric, self.spec.factor,
                               ramp_minutes=self.spec.ramp_minutes, spreads=True)
            world.faults.append(self.fault)
            self._push("broken", service=self.service, title=self.spec.title,
                       ramp_minutes=self.spec.ramp_minutes)
        elif wanted == "fix" and self.fault and self.fault.lasts_minutes >= 1e9:
            self.fault.lasts_minutes = (self.now - self.fault.starts) / MINUTE
            self._push("fixed", service=self.service)

    # ---------------------------------------------------------- what the page sees

    def _after_break(self) -> float | None:
        return (self.now - self.fault.starts) / MINUTE if self.fault else None

    def _check_rule(self, fired: list[tuple[str, str]]) -> None:
        for service, metric in fired:
            self._push("rule", service=service, metric=metric, after=self._after_break())

    def _tick(self, samples: list, watcher: Watcher) -> None:
        values: dict[str, dict[str, float]] = {}
        for service, metric, _, value in samples:
            values.setdefault(service, {})[metric] = value
        status = {}
        for detection in watcher.detections():
            for service in detection.services:
                status[service] = "source" if service == detection.service else "affected"
        self._push("tick", values=values, status=status)

    def _report(self, desk: Desk, watcher: Watcher) -> None:
        """Send every incident that has something new to say."""
        for incident in list(desk.incidents.values()):
            sent = self._reported.get(incident.id, 0)
            if len(incident.timeline) == sent:
                continue
            self._reported[incident.id] = len(incident.timeline)
            ours = self.fault is not None and self.service in incident.services
            first = ours and not self._announced
            self._announced = self._announced or ours
            self._push("incident", incident=incident.summary(), new=incident.timeline[sent:],
                       ours=ours, after=self._after_break() if first else None,
                       onset=self._onset(incident, watcher))

    @staticmethod
    def _onset(incident: Incident, watcher: Watcher) -> dict[str, Any] | None:
        """When it began and how sure that is, from the sharpest view of the suspect service."""
        for detection in watcher.detections():
            own = [s for s in detection.shifts if s.service == incident.service]
            if own:
                s = min(own, key=lambda s: s.range_minutes)
                return {"at": s.started_at.isoformat(), "earliest": s.earliest.isoformat(),
                        "latest": s.latest.isoformat(), "range_minutes": s.range_minutes}
        return None

    def _forward(self, desk: Desk, incident_id: str):
        def forward(event: dict[str, Any]) -> None:
            if event["type"] != "candidates":
                return
            incident = desk.incidents[incident_id]
            ours = self.fault is not None and self.service in incident.services
            if ours:
                self._shortlist = [c["sha"] for c in event["candidates"]]
            self._push("suspects", incident_id=incident_id, ours=ours, started_at=incident.started_at,
                       **{k: event[k] for k in ("candidates", "none_probability", "considered",
                                                "lookback_hours", "ranker_pick")})
        return forward

    def _answer(self) -> None:
        """The label from the benchmark, told straight: where the ranker really had it."""
        sha = self.record.get("ground_truth_sha")
        self._push("answer", sha=sha, incident=self.spec.incident, noticed=self._announced,
                   subject=self.record.get("ground_truth_subject", ""),
                   cause=self.record.get("cause", ""),
                   rank=self._shortlist.index(sha) + 1 if sha in self._shortlist else None)


class WatchManager:
    """One watch at a time: starting another stops the last."""

    def __init__(self, pilots: Pilots | None = None):
        self.pilots = pilots or Pilots()
        self.current: Watch | None = None
        self._lock = threading.Lock()

    def start(self, fault_id: str, speed: float = 1.0) -> Watch:
        fault = next((f for f in FAULTS if f.id == fault_id and f.incident in _records()), None)
        if fault is None:
            raise KeyError(fault_id)
        with self._lock:
            if self.current:
                self.current.stopped.set()
            watch = self.current = Watch(fault, self.pilots, speed)
        threading.Thread(target=watch.play, daemon=True, name=f"watch-{watch.id}").start()
        return watch

    def get(self, watch_id: str) -> Watch:
        if self.current is None or self.current.id != watch_id:
            raise KeyError(watch_id)
        return self.current
