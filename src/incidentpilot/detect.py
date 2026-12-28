"""Notice incidents from metrics, without being told what normal is.

Each series learns its own level, daily shape and noise from its recent past, so nothing has
to be configured per metric. A change is declared when evidence piles up across several
minutes (a CUSUM), not when a line is crossed: one odd sample never pages anybody, and a small
but steady shift eventually does.

When something is declared, the detector works back to when it *began*, by asking which start
time best explains the recent samples as a jump or a ramp. The answer comes with a range, and
the ranker trusts timing in proportion to how narrow that range is (`ranking.onset_certainty`).
"""

from __future__ import annotations

import logging
import math
import statistics
import threading
from bisect import bisect_left
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .impact import dependents_of
from .models import Alert

log = logging.getLogger("incidentpilot.detect")

BUCKET = 60                     # seconds; samples are averaged into one point per bucket
DAY = 86400 // BUCKET
BLOCK = 15                      # points per step of the learned daily shape
RELEVEL = 5                     # points between updates of the current level

WARMUP = 60                     # points before a series is judged at all
LOCAL = 120                     # points of recent past that define the current level
SETTLE = 10                     # newest points left out of it, so a fault cannot hide itself
NOISE = 360                     # points of residuals that define the noise
KEEP = 8 * DAY                  # how long the daily shape remembers

# CUSUM, in units of the series' own noise. A sample contributes at most CAP, so it takes at
# least three bad minutes in a row to declare anything however extreme they are.
SLACK = 0.75
CAP = 5.0
DECLARE = 12.0
QUIET_MARGIN = 1.4              # stay this far above the worst wobble seen while healthy

# The smallest change worth waking somebody for, as a share of the normal level.
HARMFUL = 0.10
EITHER_WAY = 0.20               # when it is not known which direction is bad
TRAFFIC_SURGE = 0.50            # traffic falling is a symptom; rising a little is a good day

ONSET_LOOKBACK = 90             # points searched for the start
MAX_CAUTION = 4.0               # false alarms can only ever quieten a series this much
RECOVER_WITHIN = 2.5            # noise units...
RECOVER_FOR = 5                 # ...for this many points in a row
NEW_NORMAL_AFTER = 6 * 60       # a shift that lasts this long is how things are now
MAX_SERIES = 5_000              # a label gone wild must not eat all the memory

# Which way is bad. Anything unrecognised is watched in both directions.
_BAD_UP = ("error", "latency", "lag", "queue", "saturation", "restart", "memory", "cpu",
           "duration", "timeout", "failure", "age", "wait")
_BAD_DOWN = ("hit_ratio", "success", "availability", "throughput", "free", "conversion")
_TRAFFIC = ("rps", "qps", "requests", "traffic")


def bad_directions(metric: str) -> dict[int, float]:
    """Direction -> the smallest change that way worth declaring."""
    name = metric.lower()
    if any(word in name for word in _BAD_DOWN):
        return {-1: HARMFUL}
    if any(word in name for word in _BAD_UP):
        return {1: HARMFUL}
    if any(word in name for word in _TRAFFIC):
        return {-1: HARMFUL, 1: TRAFFIC_SURGE}
    return {1: EITHER_WAY, -1: EITHER_WAY}


def least_from_zero(metric: str) -> float:
    """What counts as a full-sized change for a series that is normally exactly zero, where a share
    of the normal level means nothing: half a percent of requests failing, or five errors a minute."""
    name = metric.lower()
    if any(word in name for word in ("error", "fail", "timeout")):
        return 0.005 if "rate" in name or "ratio" in name else 5.0
    return 1e-9


@dataclass
class Shift:
    """A declared change in one series."""

    service: str
    metric: str
    detected_at: datetime
    started_at: datetime
    earliest: datetime
    latest: datetime
    before: float
    after: float
    direction: int
    sigmas: float

    @property
    def range_minutes(self) -> float:
        return (self.latest - self.earliest).total_seconds() / 60.0


class Series:
    """One metric of one service."""

    def __init__(self, service: str, metric: str):
        self.service, self.metric = service, metric
        self.directions = bad_directions(metric)
        self.times: deque[int] = deque(maxlen=NOISE)        # bucket numbers
        self.values: deque[float] = deque(maxlen=NOISE)
        self.expected: deque[float] = deque(maxlen=NOISE)
        self.off: deque[float] = deque(maxlen=ONSET_LOOKBACK)       # distance from expected
        self.blocks: dict[int, float] = {}                  # block number -> its median value
        self._block: list[float] = []                       # healthy points of the open block
        self._block_shape: dict[int, float | None] = {}     # cache for the two blocks in use
        self.residuals: deque[float] = deque(maxlen=NOISE)
        self.recent: deque[tuple[float, float | None]] = deque(maxlen=LOCAL + SETTLE)
        #                                                   healthy (value, daily shape then)
        self.noise = 0.0
        self.level = self.slope = self.typical = 0.0
        self.from_zero = self.floor = least_from_zero(metric)
        self.shaped = False
        self.level_at: int | None = None
        self.sums = {d: 0.0 for d in self.directions}
        self.wobble = {d: 0.0 for d in self.directions}     # peak of the current excursion
        self.worst_quiet = 0.0          # highest peak that came back down by itself
        self.caution = 1.0              # raised when a responder calls it a false alarm
        self.shift: Shift | None = None
        self._calm = 0
        self._since_noise = 0
        self._bucket: int | None = None
        self._sum = self._n = 0.0

    @property
    def name(self) -> str:
        return f"{self.service}/{self.metric}"

    # ------------------------------------------------------------------- input

    def add(self, when: datetime, value: float) -> Shift | None:
        """Take one sample. Returns a Shift at the moment one is declared."""
        if not math.isfinite(value):
            return None
        bucket = int(when.timestamp()) // BUCKET
        if self._bucket is None:
            self._bucket = bucket
        if bucket < self._bucket:
            return None                 # late arrival; that minute is already judged
        declared = None
        if bucket > self._bucket:
            declared = self._close()
            self._bucket = bucket
        self._sum += value
        self._n += 1
        return declared

    def _close(self) -> Shift | None:
        value, bucket = self._sum / self._n, self._bucket
        self._sum = self._n = 0.0
        return self._point(bucket, value)

    # ------------------------------------------------------------------- normal

    def _shape_of(self, block: int) -> float | None:
        if block not in self._block_shape:
            if len(self._block_shape) > 4:
                self._block_shape.clear()
            per_day = DAY // BLOCK
            seen = [self.blocks[block - d * per_day] for d in range(1, 8)
                    if block - d * per_day in self.blocks]
            self._block_shape[block] = statistics.median(seen) if seen else None
        return self._block_shape[block]

    def _daily_shape(self, bucket: int) -> float | None:
        """What this time of day usually looks like: the median of the days on record, read
        between the centres of neighbouring blocks."""
        at = (bucket - (BLOCK - 1) / 2) / BLOCK
        left = math.floor(at)
        a, b = self._shape_of(left), self._shape_of(left + 1)
        if a is None or b is None:
            return a if b is None else b
        return a + (b - a) * (at - left)

    def _relevel(self, bucket: int) -> None:
        """The current level, from the last two hours less the newest minutes. With a day on
        record it is a multiple of the daily shape, because traffic, latency and their noise all
        scale: a quiet Sunday is the same day, smaller. Without one, a steady trend is followed."""
        history = list(self.recent)
        history = history[:-SETTLE] if len(history) > SETTLE + 4 else history
        values = [v for v, _ in history]
        typical = self.typical = statistics.median(values)
        self.level_at, self.slope = bucket, 0.0
        self.floor = max(0.1 * typical, 1e-9) if typical > 0 else max(*map(abs, values), self.from_zero)
        self.shaped = all(s for _, s in history)
        if self.shaped:
            self.level = statistics.median(v / s for v, s in history)
            return
        size = len(values) // 4
        if size < 10:
            self.level = typical
            return
        quarters = [statistics.median(values[i * size:(i + 1) * size]) for i in range(3)]
        quarters.append(statistics.median(values[-size:]))
        rises = [b - a for a, b in zip(quarters, quarters[1:])]
        # Only a trend that runs right through is one. A step shows up in at most two of these,
        # and projecting it onwards would invent a change that never happened.
        if min(rises) > 0 or max(rises) < 0:
            self.slope = math.copysign(min(map(abs, rises)), rises[-1]) / size
        self.level = quarters[-1] + self.slope * (size / 2 + SETTLE)

    def _expect(self, bucket: int, shape: float | None) -> float:
        if self.level_at is None or (self.shift is None and bucket - self.level_at >= RELEVEL):
            self._relevel(bucket)
        if self.shaped:
            # No shape for this very minute (a gap on the days on record): carry the level over.
            return self.level * shape if shape else self.typical
        ahead = 0.0 if self.shift else self.slope * (bucket - self.level_at)
        return max(0.0, self.level + ahead)

    # ------------------------------------------------------------------- one point

    def _point(self, bucket: int, value: float) -> Shift | None:
        shape = self._daily_shape(bucket)
        expected = self._expect(bucket, shape) if self.recent else value
        off = (value - expected) / max(abs(expected), self.floor)   # as a share of the level
        self.times.append(bucket)
        self.values.append(value)
        self.expected.append(expected)
        self.off.append(off)
        self._record_block(bucket, value)

        if self.shift is not None:
            self._watch_recovery(bucket, value, off)
            return None

        if len(self.recent) >= WARMUP:
            for d, smallest in self.directions.items():
                z = off / max(self.noise, smallest)
                self.sums[d] = max(0.0, self.sums[d] + min(d * z, CAP) - SLACK)
                if self.sums[d] >= self._limit():
                    return self._declare(bucket, d, expected)
                # An excursion that comes back by itself shows what healthy looks like here, and
                # raises the bar. One that ends in an incident does not.
                self.wobble[d] = max(self.wobble[d], self.sums[d])
                if self.sums[d] == 0.0:
                    self.worst_quiet = max(self.worst_quiet, self.wobble[d])
                    self.wobble[d] = 0.0
            self.worst_quiet *= 0.9999          # and is slowly forgotten: half in five days
        self._learn(value, shape, off)
        return None

    def _record_block(self, bucket: int, value: float) -> None:
        if bucket % BLOCK == 0:
            if len(self._block) >= BLOCK // 2:
                self.blocks[bucket // BLOCK - 1] = statistics.median(self._block)
                self.blocks.pop((bucket - KEEP) // BLOCK, None)
            self._block = []
        if self.shift is None:
            self._block.append(value)
        else:
            self._block = []

    def _learn(self, value: float, shape: float | None, residual: float) -> None:
        self.recent.append((value, shape))
        self.residuals.append(residual)
        self._since_noise += 1
        if self._since_noise < (30 if len(self.residuals) > LOCAL else 5):
            return
        self._since_noise = 0
        r = list(self.residuals)
        middle = statistics.median(r)
        spread = 1.4826 * statistics.median(abs(v - middle) for v in r)
        if len(r) < WARMUP or spread <= 0:
            self.noise = spread
            return
        # Neighbouring minutes move together, so ten bad ones are not ten independent pieces of
        # evidence. How much they do is learned as well, and widens the noise to match.
        step = 1.4826 * statistics.median(abs(b - a) for a, b in zip(r, r[1:]))
        together = min(0.9, max(0.0, 1.0 - (step / spread) ** 2 / 2))
        self.noise = spread * math.sqrt((1 + together) / (1 - together))

    def _limit(self) -> float:
        # An hour of history is a poor guide to what is normal, so a new series has to show
        # nearly twice the evidence at first, easing off as the noise window fills.
        young = 2.0 - len(self.residuals) / NOISE
        return max(DECLARE, min(self.worst_quiet, 3 * DECLARE) * QUIET_MARGIN) * self.caution * young

    # ------------------------------------------------------------------- onset

    def _declare(self, bucket: int, direction: int, expected: float) -> Shift:
        n = len(self.off)
        sigma = max(self.noise, self.directions[direction])
        z = [direction * off / sigma for off in self.off]
        times = [self.times[-i] for i in range(n, 0, -1)]
        weights = _start_weights(z)
        total, run, marks = sum(weights), 0.0, []
        cumulative = []
        for w in weights:
            run += w / total
            cumulative.append(run)
        for q in (0.05, 0.5, 0.95):
            marks.append(times[min(bisect_left(cumulative, q), n - 1)])
        peak = [self.values[-i] for i in range(1, 4)]
        self.shift = Shift(
            service=self.service, metric=self.metric,
            detected_at=_at(bucket + 1), started_at=_at(marks[1]), earliest=_at(marks[0]),
            latest=_at(marks[2] + 1), before=expected, after=statistics.median(peak),
            direction=direction, sigmas=max(z[-3:]),
        )
        self._calm = 0
        # The level must not have learned from the fault's first minutes.
        began = sum(1 for t in times if t >= marks[0])
        for _ in range(min(began - 1, len(self.recent) - WARMUP)):
            self.recent.pop()
            if self.residuals:
                self.residuals.pop()
        self._block = []
        self._relevel(bucket)
        return self.shift

    # ------------------------------------------------------------------- recovery

    def _watch_recovery(self, bucket: int, value: float, off: float) -> None:
        shift = self.shift
        shift.after = value
        off *= shift.direction / max(self.noise, self.directions[shift.direction])
        self._calm = self._calm + 1 if off <= RECOVER_WITHIN else 0
        lasted = bucket - int(shift.detected_at.timestamp()) // BUCKET
        if self._calm >= RECOVER_FOR:
            self._reset()
        elif lasted >= NEW_NORMAL_AFTER:
            self.recent.clear()
            self.residuals.clear()
            self.blocks.clear()
            self._block_shape.clear()
            self._reset()

    def _reset(self) -> None:
        self.shift = None
        self.sums = {d: 0.0 for d in self.directions}
        self.wobble = {d: 0.0 for d in self.directions}
        self.level_at = None
        self._calm = 0


def _at(bucket: int) -> datetime:
    return datetime.fromtimestamp(bucket * BUCKET, tz=timezone.utc)


def _start_weights(z: list[float]) -> list[float]:
    """Relative probability that the change began at each sample, given noise-scaled residuals.

    Two shapes are tried from every start: a jump to a new level, and a steady ramp. The height
    is whatever fits best, so neither needs to be known. Samples are assumed noisier than the
    model says (hence the 4), because consecutive minutes are never truly independent.
    """
    n = len(z)
    scores = []
    for start in range(n):
        tail = z[start:]
        m = len(tail)
        jump = max(sum(tail), 0.0) ** 2 / m
        steps = m * (m + 1) * (2 * m + 1) / 6
        ramp = max(sum((i + 1) * v for i, v in enumerate(tail)), 0.0) ** 2 / steps
        scores.append(max(jump, ramp))
    best = max(scores)
    return [math.exp((s - best) / (2 * 4)) for s in scores]


# --------------------------------------------------------------------- many series


@dataclass
class Detection:
    """One problem, as it looks right now: every series that moved, and where it points."""

    service: str
    shifts: list[Shift]
    services: list[str]                     # every service affected, the suspect first
    started_at: datetime = field(init=False)

    def __post_init__(self) -> None:
        own = [s for s in self.shifts if s.service == self.service]
        self.started_at = min(own, key=lambda s: s.range_minutes).started_at

    def to_alert(self, now: datetime, service: str | None = None) -> Alert:
        """This problem as an alert from one of the services it touches (the suspect by default)."""
        service = service or self.service
        own = sorted((s for s in self.shifts if s.service == service), key=lambda s: -s.sigmas)
        sharpest = min(own, key=lambda s: s.range_minutes)
        started_at = sharpest.started_at
        lead = own[0]
        lines = [f"{s.metric} went from {_show(s.metric, s.before)} to {_show(s.metric, s.after)}."
                 for s in own]
        others = [s for s in self.services if s != service]
        if others:
            lines.append(f"Also affected: {', '.join(others)}.")
        metrics = {
            "onset_range_minutes": round(sharpest.range_minutes, 1),
            "duration_minutes": round(max(1.0, (now - started_at).total_seconds() / 60), 1),
        }
        for s in own:
            if "error" in s.metric:
                metrics["error_rate_before"] = max(0.0, s.before)
                metrics["error_rate_after"] = min(1.0, max(0.0, s.after))
            else:
                metrics[s.metric] = s.after
        stamp = started_at.strftime("%Y%m%d%H%M")
        return Alert(
            fingerprint=f"watch-{service}-{stamp}", source="incidentpilot-watch",
            service=service, severity=self._severity(own),
            title=f"{service} {lead.metric} {_show(lead.metric, lead.after)} "
                  f"(normally {_show(lead.metric, lead.before)})",
            description=" ".join(lines), started_at=started_at,
            labels={"detected_by": "incidentpilot"}, metrics=metrics,
        )

    @property
    def series(self) -> list[str]:
        return [f"{s.service}/{s.metric}" for s in self.shifts]

    @staticmethod
    def _severity(own: list[Shift]) -> str:
        errors = max((s.after for s in own if "error" in s.metric), default=0.0)
        growth = max(s.after / s.before if s.before > 0 and s.direction > 0 else 1.0 for s in own)
        if errors >= 0.05:
            return "sev1"
        return "sev2" if errors >= 0.01 or growth >= 3 else "sev3"


def _show(metric: str, value: float) -> str:
    if "rate" in metric or "ratio" in metric or "saturation" in metric:
        return f"{value:.1%}" if value < 0.1 else f"{value:.0%}"
    if metric.endswith("_ms"):
        return f"{value:,.0f} ms"
    return f"{value:,.0f}" if abs(value) >= 10 else f"{value:.2g}"


class Watcher:
    """Every series of every service, and the grouping between them. Thread-safe."""

    def __init__(self, topology: dict | None = None):
        self.topology = topology or {}
        self.series: dict[tuple[str, str], Series] = {}
        self._full = False
        self._lock = threading.Lock()

    def ingest(self, samples: list[tuple[str, str, datetime, float]]) -> list[Shift]:
        """Take (service, metric, when, value) samples; return the shifts declared by them."""
        declared = []
        with self._lock:
            for service, metric, when, value in samples:
                key = (service, metric)
                if key not in self.series:
                    if len(self.series) >= MAX_SERIES:
                        if not self._full:
                            log.error("already watching %d series; new ones are ignored", MAX_SERIES)
                        self._full = True
                        continue
                    self.series[key] = Series(service, metric)
                shift = self.series[key].add(when, float(value))
                if shift:
                    declared.append(shift)
        return declared

    def active(self) -> list[Shift]:
        with self._lock:
            return [s.shift for s in self.series.values() if s.shift is not None]

    def false_alarm(self, names: list[str]) -> list[str]:
        """Make these series ("service/metric") less jumpy: 1.5x the evidence next time, and at
        most 4x however often it happens."""
        with self._lock:
            touched = [s for s in self.series.values() if s.name in names]
            for s in touched:
                s.caution = min(MAX_CAUTION, s.caution * 1.5)
            return [s.name for s in touched]

    def detections(self) -> list[Detection]:
        """Active shifts grouped into problems, each pointing at its likeliest source."""
        shifts = self.active()
        broken: dict[str, list[Shift]] = {}
        for s in shifts:
            broken.setdefault(s.service, []).append(s)
        out, left = [], set(broken)
        while left:
            group, stack = set(), [min(left)]
            while stack:
                name = stack.pop()
                if name in group:
                    continue
                group.add(name)
                stack += [o for o in left - group
                          if o in self._linked(name) and _close_in_time(broken[name], broken[o])]
            left -= group
            source = self._source(group, broken)
            rest = sorted(group - {source}, key=lambda n: min(s.started_at for s in broken[n]))
            out.append(Detection(service=source, services=[source, *rest],
                                 shifts=[s for n in [source, *rest] for s in broken[n]]))
        return out

    def _linked(self, service: str) -> set[str]:
        spec = self.topology.get("services", {}).get(service, {})
        return set(spec.get("depends_on", [])) | set(dependents_of(service, self.topology))

    def _source(self, group: set[str], broken: dict[str, list[Shift]]) -> str:
        """The service that broke while everything it depends on was fine. Failures travel from
        a dependency to its callers, so that is where the problem lives. Ties go to whichever
        moved first."""
        services = self.topology.get("services", {})
        roots = [n for n in group if not set(services.get(n, {}).get("depends_on", [])) & group]
        return min(roots or group, key=lambda n: (min(s.started_at for s in broken[n]), n))


def _close_in_time(a: list[Shift], b: list[Shift], within: timedelta = timedelta(minutes=30)) -> bool:
    return abs(min(s.started_at for s in a) - min(s.started_at for s in b)) <= within
