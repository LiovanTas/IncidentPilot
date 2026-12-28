"""What traces say: who calls whom, where the time goes, and where errors start.

Three things come out of a batch of spans:

  the service map   built from real calls, so nobody has to draw one
  own time          how long each service took itself, with the calls it waited on taken out
  the wire          for each caller and callee, the caller's view of a call minus the callee's.
                    When that grows the callee is fine and the way to it is not.

An error counts against the service where it began. A caller that failed only because something it
called failed is a victim.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Iterable

BUCKETS_PER_E = 10          # duration histogram resolution: about 10% per bucket


@dataclass(slots=True)
class Span:
    trace_id: str
    span_id: str
    parent_id: str
    service: str
    operation: str
    start: float                # epoch seconds
    duration_ms: float
    error: bool = False
    peer: str = ""              # the service being called, when the instrumentation says so


class Dist:
    """Durations as counts in logarithmic buckets: small, mergeable, good to about 10%."""

    __slots__ = ("n", "buckets")

    def __init__(self, buckets: dict[int, int] | None = None):
        self.buckets: dict[int, int] = dict(buckets or {})
        self.n = sum(self.buckets.values())

    def add(self, ms: float, count: int = 1) -> None:
        b = round(math.log(max(ms, 0.001)) * BUCKETS_PER_E)
        self.buckets[b] = self.buckets.get(b, 0) + count
        self.n += count

    def merge(self, other: "Dist") -> None:
        for b, c in other.buckets.items():
            self.buckets[b] = self.buckets.get(b, 0) + c
        self.n += other.n

    def quantile(self, q: float) -> float:
        if not self.n:
            return 0.0
        want, run = q * self.n, 0
        for b in sorted(self.buckets):
            run += self.buckets[b]
            if run >= want:
                return math.exp(b / BUCKETS_PER_E)
        return math.exp(max(self.buckets) / BUCKETS_PER_E)


@dataclass
class Calls:
    """One caller and callee."""

    calls: int = 0
    errors: int = 0
    total: Dist = field(default_factory=Dist)       # as the caller saw it
    wire: Dist = field(default_factory=Dist)        # less the callee's own span, where there is one


@dataclass
class Work:
    """One service."""

    requests: int = 0
    errors: int = 0                                 # that began here
    own: Dist = field(default_factory=Dist)


_WORD = re.compile(r"[^a-z0-9]+")


def _plain(name: str) -> str:
    return _WORD.sub("", name.lower())


class PeerGuesser:
    """Names the callee of a client span when nothing was recorded on the other side, from an
    operation such as 'hipstershop.CartService/GetCart' and the services known to exist."""

    def __init__(self, services: Iterable[str]):
        self.names = sorted({s for s in services if len(_plain(s)) >= 4}, key=lambda s: -len(_plain(s)))
        self._plain = [(_plain(s), s) for s in self.names]
        self._known: dict[tuple[str, str], str] = {}

    def __call__(self, service: str, operation: str) -> str:
        key = (service, operation)
        if key not in self._known:
            target = operation.rsplit("/", 1)[0] if "/" in operation[1:] else operation
            flat, found = _plain(target), ""
            for plain, name in self._plain:
                if plain in flat and name != service:
                    found = name
                    break
            self._known[key] = found
        return self._known[key]


class TraceStats:
    """Totals over a period. Feed it whole traces where possible: a child that arrives in a
    different batch from its parent is counted as the parent's own time."""

    def __init__(self) -> None:
        self.calls: dict[tuple[str, str], Calls] = {}
        self.work: dict[str, Work] = {}
        self.traces = 0

    def _call(self, caller: str, callee: str) -> Calls:
        return self.calls.setdefault((caller, callee), Calls())

    def _work(self, service: str) -> Work:
        return self.work.setdefault(service, Work())

    def add_trace(self, spans: list[Span], guess: PeerGuesser | None = None) -> None:
        self.traces += 1
        by_id = {s.span_id: s for s in spans}
        children: dict[str, list[Span]] = {}
        for s in spans:
            if s.parent_id and s.parent_id in by_id and s.parent_id != s.span_id:
                children.setdefault(s.parent_id, []).append(s)
        for s in spans:
            kids = children.get(s.span_id, [])
            parent = by_id.get(s.parent_id)
            enters = parent is None or parent.service != s.service      # work arriving at a service
            away = [k for k in kids if k.service != s.service]
            peer = "" if away or not (s.peer or guess) or (enters and not s.peer) \
                else s.peer or guess(s.service, s.operation)
            if peer == s.service:
                peer = ""

            if away or peer:
                callee = away[0].service if away else peer
                call = self._call(s.service, callee)
                call.calls += 1
                call.errors += s.error
                call.total.add(s.duration_ms)
                if away:
                    call.wire.add(max(s.duration_ms - _covered(away), 0.0))
            work = self._work(s.service)
            if enters:
                work.requests += 1
            if s.error and not any(k.error for k in kids):
                # A call that failed with nothing failing on record at the other end failed over
                # there, or on the way: either way it is not the caller's doing.
                self._work(peer or (away[0].service if away and not enters else s.service)).errors += 1
            if not peer and not away:
                inside = _covered(kids) if kids else 0.0
                if enters or not kids:
                    work.own.add(max(s.duration_ms - inside, 0.0))

    def add_spans(self, spans: Iterable[Span], guess: PeerGuesser | None = None) -> None:
        by_trace: dict[str, list[Span]] = {}
        for s in spans:
            by_trace.setdefault(s.trace_id, []).append(s)
        for group in by_trace.values():
            self.add_trace(group, guess)

    def merge(self, other: "TraceStats") -> None:
        self.traces += other.traces
        for key, c in other.calls.items():
            mine = self.calls.setdefault(key, Calls())
            mine.calls += c.calls
            mine.errors += c.errors
            mine.total.merge(c.total)
            mine.wire.merge(c.wire)
        for name, w in other.work.items():
            mine_w = self._work(name)
            mine_w.requests += w.requests
            mine_w.errors += w.errors
            mine_w.own.merge(w.own)

    def dependencies(self, least: int = 3) -> dict[str, list[str]]:
        """Service -> what it calls. A handful of calls is needed: one stray span is not an edge."""
        out: dict[str, set[str]] = {}
        for (caller, callee), c in self.calls.items():
            out.setdefault(callee, set())
            if c.calls >= least:
                out.setdefault(caller, set()).add(callee)
        return {name: sorted(callees) for name, callees in out.items()}


def _covered(spans: list[Span]) -> float:
    """Milliseconds covered by these spans, counting overlaps (parallel calls) once."""
    if len(spans) == 1:
        return spans[0].duration_ms
    total, until = 0.0, -math.inf
    for start, end in sorted((s.start * 1000, s.start * 1000 + s.duration_ms) for s in spans):
        if end > until:
            total += end - max(start, until)
            until = end
    return total


def merge_topology(topology: dict, dependencies: dict[str, list[str]]) -> dict:
    """The declared service map plus every edge seen in traces. What people wrote about a service
    (owner, tier, paths) is kept; calls that really happened are added to it."""
    services = {name: dict(spec) for name, spec in topology.get("services", {}).items()}
    for name, callees in dependencies.items():
        spec = services.setdefault(name, {})
        spec["depends_on"] = sorted(set(spec.get("depends_on", [])) | {c for c in callees if c != name})
    return {**topology, "services": services}
