"""Which service broke, and how, from metrics, logs and traces together.

When one service fails, everything that calls it looks broken too. This compares every service
before and after the trouble began, turns what changed into a few comparable strengths, and asks
which service explains the others. The weights in `rca_weights.json` were fitted on real failures
injected into running systems (`eval/rcaeval`), not typed in.

It needs no configuration: metric names are read for what they measure, and the service map can
come from traces.
"""

from __future__ import annotations

import json
import math
import re
import statistics
from bisect import bisect_left
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from .logs import LogChange, surprise
from .traces import Dist, TraceStats

WEIGHTS_PATH = Path(__file__).resolve().parent / "rca_weights.json"

# What a metric measures, read off its name. First match wins.
_KINDS: tuple[tuple[str, re.Pattern], ...] = tuple((kind, re.compile(pattern, re.I)) for kind, pattern in (
    ("latency", r"latenc|duration|response.?time|p\d\d(?:_|$)"),
    ("errors", r"error|fail|5xx|exception|timeout|unavailab"),
    ("cpu", r"cpu|throttl|load.?avg"),
    ("disk", r"disk|_fs_|filesystem|blkio|iops|inode|volume"),
    ("memory", r"mem|heap|rss|\bgc\b|oom"),
    ("network", r"socket|network|packet|tcp|connection|bandwidth"),
    ("queue", r"queue|lag|backlog|depth|pending"),
    ("restarts", r"restart|crash"),
    ("traffic", r"workload|load|rps|qps|request|traffic|throughput|hits"),
))
METRIC_KINDS = ("cpu", "memory", "disk", "network", "latency", "errors", "traffic", "queue", "restarts")

# Smallest change worth anything, as a share of the normal level: a CPU that wobbles by a hundredth
# of a core on an idle service is not news however quiet it usually is.
_FLOOR = {"cpu": 0.10, "memory": 0.03, "disk": 0.10, "network": 0.10, "latency": 0.10,
          "errors": 0.10, "traffic": 0.10, "queue": 0.15, "restarts": 0.5}
# And in its own units, for series that normally sit at zero.
_ABSOLUTE = {"errors": 0.005, "latency": 0.0005}

Points = tuple[Sequence[float], Sequence[float]]        # times (epoch seconds, ascending), values


def kind_of(metric: str) -> str | None:
    for kind, pattern in _KINDS:
        if pattern.search(metric):
            return kind
    return None


@dataclass
class Change:
    """One thing about one service that is different since the trouble began."""

    service: str
    kind: str                   # a metric kind, or one of _DIRECT
    what: str                   # the metric, edge or log pattern
    before: float
    after: float
    strength: float             # comparable across kinds: log of how unusual it is
    source: str                 # metric | trace | log
    peak: float = 0.0           # the same for its worst moment rather than its typical one
    caller: str = ""            # for something seen on a call, who was calling


def _quantile(ordered: Sequence[float], q: float) -> float:
    at = q * (len(ordered) - 1)
    low = int(at)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (at - low)


def _strength(deviation: float) -> float:
    return math.log1p(min(max(deviation, 0.0), 1e6))


def metric_change(service: str, metric: str, points: Points, onset: float,
                  until: float, guard: float = 0.0) -> Change | None:
    """How far a series moved, in units of its own wobble before the onset. The last `guard`
    seconds before it count as neither: an onset read off the data is often a little late."""
    kind = kind_of(metric)
    if kind is None:
        return None
    times, values = points
    split, stop = bisect_left(times, onset), bisect_left(times, until)
    before = sorted(v for v in values[:bisect_left(times, onset - guard)] if math.isfinite(v))
    after = [v for v in values[split:stop] if math.isfinite(v)]
    if len(before) < 5 or len(after) < 3:
        return None
    normal = _quantile(before, 0.5)
    wobble = (_quantile(before, 0.75) - _quantile(before, 0.25)) / 1.349
    # The tails as well: a series with rare healthy spikes has a small middle and a long reach.
    reach = (_quantile(before, 0.98) - _quantile(before, 0.02)) / 4.1
    scale = max(wobble, reach, _FLOOR[kind] * abs(normal), _ABSOLUTE.get(kind, 0.0), 1e-9)
    if normal == 0 and wobble == 0 and reach == 0 and kind not in _ABSOLUTE:
        # Always zero until now. Any movement is news; its size only means something next to itself.
        scale = max(max(map(abs, after)) / 20.0, 1e-9)
    settled = sorted(after[len(after) // 5:])       # skip the climb, if there was one
    typical, high, low = _quantile(settled, 0.5), _quantile(settled, 0.9), _quantile(settled, 0.1)
    up, down = (typical - normal) / scale, (normal - typical) / scale
    if kind == "traffic":
        deviation, worst = down, (normal - low) / scale             # losing traffic is the symptom
    elif kind in ("errors", "latency", "queue", "restarts"):
        deviation, worst = up, (high - normal) / scale
    else:
        deviation, worst = max(up, 0.5 * down), max((high - normal), 0.5 * (normal - low)) / scale
    return Change(service, kind, metric, normal, typical, _strength(deviation), "metric", _strength(worst))


# ---------------------------------------------------------------------------- traces


def _slower(before: Dist, after: Dist, least: int = 15) -> tuple[float, float, float]:
    """(strength, before, after) for a change in durations, on whichever of the middle and the
    slow end moved more. Tenfold slower scores the same whether from 1 ms or 100 ms."""
    if before.n < least or after.n < least:
        return 0.0, before.quantile(0.5), after.quantile(0.5)
    best = (0.0, before.quantile(0.5), after.quantile(0.5))
    for q in (0.5, 0.9):
        b, a = before.quantile(q), after.quantile(q)
        # An extra millisecond on a microsecond of work is a large ratio and no trouble at all.
        grown = math.log((a + 1.0) / (b + 1.0))
        if grown > best[0]:
            best = (grown, b, a)
    return best


def trace_changes(before: TraceStats, after: TraceStats, minutes_before: float,
                  minutes_after: float) -> list[Change]:
    out = []
    for name in set(before.work) | set(after.work):
        b, a = before.work.get(name), after.work.get(name)
        if b and a:
            grown, was, now = _slower(b.own, a.own)
            if grown > 0.05:
                out.append(Change(name, "own_time", "own processing time (ms)", was, now, 2 * grown, "trace"))
        failed_b, failed_a = (b.errors if b else 0), (a.errors if a else 0)
        s = surprise(failed_b, minutes_before, failed_a, minutes_after)
        if s > 6:
            out.append(Change(name, "origin_errors", "errors starting here (per min)",
                              failed_b / minutes_before, failed_a / minutes_after, _strength(s), "trace"))
    for edge in set(before.calls) & set(after.calls):
        caller, callee = edge
        b, a = before.calls[edge], after.calls[edge]
        grown, was, now = _slower(b.wire, a.wire) if b.wire.n else _slower(b.total, a.total)
        if grown > 0.05:
            where = f"time on the way from {caller} (ms)" if b.wire.n else f"time as {caller} sees it (ms)"
            out.append(Change(callee, "wire", where, was, now, 2 * grown, "trace", caller=caller))
        s = surprise(b.errors, minutes_before, a.errors, minutes_after)
        if s > 6:
            out.append(Change(callee, "call_errors", f"failed calls from {caller} (per min)",
                              b.errors / minutes_before, a.errors / minutes_after, _strength(s), "trace",
                              caller=caller))
    return out


def _addressed(services: Iterable[str]) -> re.Pattern | None:
    """Finds a service used as an address: http://orders/, orders:8080, lookup orders, orders.shop.svc.
    The bare word is not enough, since `user` and `payment` are also just words."""
    names = "|".join(re.escape(s) for s in sorted(set(services), key=len, reverse=True) if s)
    return re.compile(rf"(?:://|@|\blookup\s+|\bhost\W{{1,3}})({names})(?![\w-])"
                      rf"|(?<![\w./-])({names})(?=:\d{{2,5}}\b|(?:\.[a-z0-9-]+)?\.svc\b)") if names else None


# An error about somebody else: the answer that came back was one, or none came back at all.
_RELAYED = re.compile(
    r"\bresponse\b.{0,40}?(?:status\w*\"?\s*[:=]\s*\"?[45]\d\d|upstream|error)|\bupstream\b"
    r"|\b(?:HttpServerError|HttpClientError|RestClient|ResourceAccess|Feign|WebClientResponse|StatusRuntime|Connect"
    r"|ConnectTimeout|SocketTimeout|UnknownHost)Exception\b"
    r"|I/O error on [A-Z]+ request|rpc error: code = (?:Unavailable|DeadlineExceeded)"
    r"|ECONNREFUSED|ECONNRESET|ETIMEDOUT|ENOTFOUND|connection (?:was )?(?:refused|reset)|no such host"
    r"|connect(?:ion)? time(?:d )?out|bad gateway|gateway time-?out|service unavailable", re.I)


def log_evidence(changes: Iterable[LogChange], services: Iterable[str] = ()) -> list[Change]:
    """New errors are kept apart from other new lines, and errors of the writer's own from those it
    passes on, which speak against whatever it called. When such a line gives another service's
    address, it is a failed call to that service."""
    out, address = [], _addressed(services)
    for c in changes:
        error = c.level == "error" and c.kind != "quiet"
        kind = "silence" if c.kind == "quiet" else "log" if not error else \
            "relayed" if _RELAYED.search(c.pattern) else "log_errors"
        out.append(Change(c.service, kind, c.pattern, c.before_per_min, c.after_per_min, c.score, "log"))
        if error and address:
            for name in {a or b for a, b in address.findall(c.example)} - {c.service}:
                out.append(Change(name, "call_errors", f"{c.service} logs: {c.pattern}", c.before_per_min,
                                  c.after_per_min, c.score, "log", caller=c.service))
    return out


# --------------------------------------------------------------------------- features

_DIRECT = ("cpu", "memory", "disk", "network", "latency", "errors", "traffic", "own_time", "wire",
           "origin_errors", "call_errors", "log_errors", "log", "silence", "relayed")
FEATURES = tuple([*(f"{k}" for k in _DIRECT), *(f"{k}_share" for k in _DIRECT),
                  "worst_share", "touching", "behind", "ahead"])
# More trouble never makes a service less suspect; only trouble in something it depends on does.
EXCUSES = frozenset({"behind", "relayed", "relayed_share"})


def service_features(changes: Iterable[Change], services: Iterable[str],
                     calls: Mapping[str, Sequence[str]] | None = None) -> dict[str, dict[str, float]]:
    """Each service as numbers. `x` is how unusual its own x is; `x_share` is the same relative to
    the most affected service, which is what tells a source from an onlooker."""
    names = sorted(set(services))
    top: dict[str, dict[str, float]] = {n: dict.fromkeys(_DIRECT, 0.0) for n in names}
    worst = dict.fromkeys(names, 0.0)
    calls_hurt: dict[tuple[str, str], float] = {}
    for c in changes:
        if c.service not in top:
            continue
        if c.caller:
            edge = (c.caller, c.service)
            calls_hurt[edge] = max(calls_hurt.get(edge, 0.0), c.strength)
        kind = {"queue": "latency", "restarts": "errors"}.get(c.kind, c.kind)
        top[c.service][kind] = max(top[c.service][kind], c.strength)
        if c.source == "metric":
            worst[c.service] = max(worst[c.service], c.peak)
    most = {k: max((top[n][k] for n in names), default=0.0) for k in _DIRECT}
    most_worst = max(worst.values(), default=0.0)
    # A sick service, or a sick network card, hurts every call it takes part in, on either end.
    # Its neighbours only see the calls they share with it.
    touching = dict.fromkeys(names, 0.0)
    for edge, strength in calls_hurt.items():
        for n in edge:
            if n in touching:
                touching[n] += strength
    most_touching = max(touching.values(), default=0.0)
    calls = calls or {}
    callers: dict[str, list[str]] = {}
    for caller, callees in calls.items():
        for callee in callees:
            callers.setdefault(callee, []).append(caller)
    # How unwell a service looks from outside: slow or failing.
    unwell = {n: max(top[n]["latency"], top[n]["errors"], top[n]["wire"], top[n]["call_errors"]) for n in names}
    sickest = max(unwell.values(), default=0.0)
    out = {}
    for n in names:
        f = dict(top[n])
        for k in _DIRECT:
            f[f"{k}_share"] = top[n][k] / most[k] if most[k] > 0.7 else 0.0
        f["worst_share"] = worst[n] / most_worst if most_worst > 0.7 else 0.0
        f["touching"] = touching[n] / most_touching if most_touching > 0.7 else 0.0
        # Something it calls is unwell, which would explain its own trouble; and its callers are
        # unwell, which it would explain.
        below = [unwell[c] for c in calls.get(n, ()) if c in unwell and c != n]
        above = [unwell[c] for c in callers.get(n, ()) if c in unwell and c != n]
        f["behind"] = max(below, default=0.0) / sickest if sickest > 0.7 else 0.0
        f["ahead"] = max(above, default=0.0) / sickest if sickest > 0.7 else 0.0
        out[n] = f
    return out


# ---------------------------------------------------------------------------- verdict


@dataclass
class Suspect:
    service: str
    probability: float
    kind: str                           # cpu | memory | disk | network | code | dependency | unknown
    changes: list[Change] = field(default_factory=list)     # its evidence, strongest first


@lru_cache(maxsize=1)
def shipped() -> dict:
    return json.loads(WEIGHTS_PATH.read_text(encoding="utf-8"))


def failure_kind(f: Mapping[str, float], weights: Mapping[str, Mapping[str, float]] | None = None) -> str:
    """What sort of failure this looks like, from the same numbers."""
    table = weights if weights is not None else shipped().get("kinds", {})
    if not table:
        return "unknown"
    scores = {kind: w.get("bias", 0.0) + sum(w.get(k, 0.0) * f[k] for k in FEATURES)
              for kind, w in table.items()}
    return max(scores, key=scores.get)


def localise(changes: list[Change], services: Iterable[str],
             calls: Mapping[str, Sequence[str]] | None = None,
             weights: Mapping[str, float] | None = None) -> list[Suspect]:
    """Every service with its probability of being where the trouble started, likeliest first."""
    features = service_features(changes, services, calls)
    if not features:
        return []
    w = weights if weights is not None else shipped()["weights"]
    scores = {n: sum(w.get(k, 0.0) * v for k, v in f.items()) for n, f in features.items()}
    top = max(scores.values())
    odds = {n: math.exp(s - top) for n, s in scores.items()}
    total = sum(odds.values())
    by_service: dict[str, list[Change]] = {}
    for c in changes:
        by_service.setdefault(c.service, []).append(c)
    out = [Suspect(n, odds[n] / total, failure_kind(features[n]) if weights is None else "unknown",
                   sorted(by_service.get(n, []), key=lambda c: -c.strength)) for n in features]
    out.sort(key=lambda s: (-s.probability, s.service))
    return out


# Many metrics drift for reasons of their own, and when a fault is in the code few others move at
# all. Something starting to fail is rarely a coincidence, so it counts as this many of them. On the
# development systems anything from 3 to 10 dates code faults much better, and the rest no worse.
FAILURE_VOTES = 5.0


def onset_from_series(series: Mapping[tuple[str, str], Points], start: float, end: float,
                      step: float = 15.0) -> float | None:
    """When the trouble began, for a window with no alert time to go by: the moment at which the
    most series changed level. None when nothing did."""
    votes: list[tuple[float, float]] = []
    for (_, metric), points in series.items():
        times, values = points
        lo, hi = bisect_left(times, start), bisect_left(times, end)
        rows = [(t, v) for t, v in zip(times[lo:hi], values[lo:hi]) if math.isfinite(v)]
        if len(rows) < 20:
            continue
        split = _best_split(rows, step)
        if split is not None:
            votes.append((split, FAILURE_VOTES if kind_of(metric) == "errors" else 1.0))
    if not votes:
        return None
    votes.sort()
    best = max((t for t, _ in votes), key=lambda t: sum(w for v, w in votes if abs(v - t) <= 2 * step))
    near = [(v, w) for v, w in votes if abs(v - best) <= 2 * step]
    half, run = sum(w for _, w in near) / 2, 0.0
    for v, w in near:
        run += w
        if run >= half:
            return v
    return best


def _best_split(rows: list[tuple[float, float]], step: float) -> float | None:
    """The time that best divides a series into two levels, or None if it is all one level."""
    cells: dict[int, list[float]] = {}
    for t, v in rows:
        cells.setdefault(int(t // step), []).append(v)
    keys = sorted(cells)
    means = [statistics.fmean(cells[k]) for k in keys]
    n = len(means)
    if n < 10:
        return None
    ordered = sorted(means)
    lo, hi = _quantile(ordered, 0.05), _quantile(ordered, 0.95)
    if hi <= lo:
        return None
    clipped = [min(max(v, lo), hi) for v in means]
    total, run = sum(clipped), 0.0
    whole = sum(v * v for v in clipped) - total * total / n
    if whole <= 0:
        return None
    best, gain = None, 0.0
    for i in range(1, n):
        run += clipped[i - 1]
        if i < 4 or n - i < 4:
            continue
        between = run * run / i + (total - run) ** 2 / (n - i) - total * total / n
        if between > gain:
            best, gain = i, between
    # Explaining most of the variance with one step is what a change looks like.
    return keys[best] * step if best is not None and gain / whole > 0.6 else None
