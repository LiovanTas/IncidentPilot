"""Made-up telemetry with realistic trouble in it, for measuring and showing the detector.

Nothing here is a recording of a real system. Each service gets a daily rhythm, noise whose
consecutive minutes are related, and occasional harmless one- or two-minute spikes, which are
what make naive detectors page people at night. Faults jump or creep, and spread to callers.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .impact import dependents_of

METRICS = ("error_rate", "latency_p99_ms", "rps", "queue_depth")

# What teams usually run instead of a detector: one line per metric, the same for every service.
GENERIC = {"error_rate": (0.05, 1), "latency_p99_ms": (1000.0, 1), "queue_depth": (10_000.0, 1)}
HOLD = 5                                # `for: 5m`, the usual Prometheus habit


class StaticRule:
    """`metric > limit for 5 minutes`, the baseline the detector is compared with. `limits` maps
    (service, metric) to (limit, which way is bad); left out, GENERIC applies to every service."""

    def __init__(self, limits: dict[tuple[str, str], tuple[float, int]] | None = None):
        self.limits, self.over, self.firing = limits, {}, set()

    def ingest(self, samples) -> list[tuple[str, str]]:
        fired = []
        for service, metric, _, value in samples:
            key = (service, metric)
            limit = GENERIC.get(metric) if self.limits is None else self.limits.get(key)
            if limit is None:
                continue
            bad = (value - limit[0]) * limit[1] > 0
            self.over[key] = self.over.get(key, 0) + 1 if bad else 0
            if not bad:
                self.firing.discard(key)
            elif self.over[key] >= HOLD and key not in self.firing:
                self.firing.add(key)
                fired.append(key)
        return fired


@dataclass
class Fault:
    service: str
    starts: datetime
    metric: str
    factor: float                       # eventual level as a multiple of normal
    ramp_minutes: float = 0.0           # 0 is a sudden jump
    lasts_minutes: float = 1e9
    spreads: bool = False               # callers degrade too, a little later and less

    def strength(self, now: datetime) -> float:
        """0 before it starts, 1 at full effect."""
        age = (now - self.starts).total_seconds() / 60.0
        if age < 0 or age >= self.lasts_minutes:
            return 0.0
        return 1.0 if self.ramp_minutes <= 0 else min(1.0, (age + 1) / self.ramp_minutes)


@dataclass
class _Shape:
    level: float
    daily: float                        # size of the daily swing, as a share of the level
    peak_hour: float
    noise: float                        # as a share of the level
    memory: float                       # how much of one minute's noise carries into the next
    state: float = 0.0
    spike: int = 0
    spike_size: float = 0.0


def _weekendness(hour_of_week: float) -> float:
    """0 on weekdays, 1 at the weekend, easing across Friday and Sunday night."""
    into = min(max((hour_of_week - 117) / 6, 0.0), 1.0)                 # Fri 21:00 to Sat 03:00
    out = min(max((hour_of_week - 165) / 6, 0.0), 1.0)                  # Sun 21:00 to Mon 03:00
    return max(into - out, (3 - hour_of_week) / 6 if hour_of_week < 3 else 0.0)


@dataclass
class World:
    """Telemetry for a set of services, one minute at a time."""

    topology: dict
    seed: int
    services: list[str] = field(default_factory=list)
    faults: list[Fault] = field(default_factory=list)
    noise_seed: int | None = None       # same services, a different run of luck

    def __post_init__(self) -> None:
        self.rng = random.Random(self.seed)
        self.services = self.services or sorted(self.topology.get("services", {}))
        self.shapes: dict[tuple[str, str], _Shape] = {}
        r = self.rng
        for name in self.services:
            rps = float(self.topology.get("services", {}).get(name, {}).get("rps", 500))
            peak = r.uniform(12, 21)
            for metric, level, daily, noise in (
                ("error_rate", 10 ** r.uniform(-3.2, -2.0), r.uniform(0.0, 0.3), r.uniform(0.10, 0.35)),
                ("latency_p99_ms", 10 ** r.uniform(1.9, 2.9), r.uniform(0.05, 0.35), r.uniform(0.04, 0.15)),
                ("rps", rps, r.uniform(0.3, 0.7), r.uniform(0.02, 0.06)),
                ("queue_depth", 10 ** r.uniform(1.0, 3.0), r.uniform(0.1, 0.5), r.uniform(0.10, 0.35)),
            ):
                self.shapes[name, metric] = _Shape(level, daily, peak + r.uniform(-1, 1), noise,
                                                   r.uniform(0.2, 0.7))
        if self.noise_seed is not None:
            self.rng = random.Random(self.noise_seed)

    def minute(self, now: datetime) -> list[tuple[str, str, datetime, float]]:
        hour = now.hour + now.minute / 60.0
        weekend = 1.0 - 0.2 * _weekendness(now.weekday() * 24 + hour)
        return [(name, metric, now, self._value(name, metric, s, now, hour, weekend))
                for (name, metric), s in self.shapes.items()]

    def _value(self, name: str, metric: str, s: _Shape, now: datetime, hour: float,
               weekend: float) -> float:
        r = self.rng
        swing = 1.0 + s.daily * math.cos((hour - s.peak_hour) / 24 * 2 * math.pi)
        if metric == "rps":
            swing *= weekend
        s.state = s.memory * s.state + math.sqrt(1 - s.memory ** 2) * r.gauss(0, 1)
        value = s.level * swing * (1.0 + s.noise * s.state)
        if s.spike:
            s.spike -= 1
            value *= s.spike_size
        elif r.random() < 0.0007:
            s.spike, s.spike_size = r.choice((0, 1)), r.uniform(1.5, 4.0)
            if metric != "rps":
                value *= s.spike_size
        for fault in self.faults:
            value *= self._effect(fault, name, metric, now)
        return min(max(value, 0.0), 1.0) if metric == "error_rate" else max(value, 0.0)

    def _effect(self, fault: Fault, name: str, metric: str, now: datetime) -> float:
        if name == fault.service:
            if metric != fault.metric:
                return 1.0
            return 1.0 + (fault.factor - 1.0) * fault.strength(now)
        if not fault.spreads or metric not in ("error_rate", "latency_p99_ms"):
            return 1.0
        if name not in dependents_of(fault.service, self.topology):
            return 1.0
        late = fault.strength(now - timedelta(minutes=2))
        return 1.0 + (max(fault.factor, 1 / max(fault.factor, 1e-6)) - 1.0) * 0.5 * late
