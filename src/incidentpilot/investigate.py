"""What the telemetry says about an incident, before anybody (or any model) reasons about it.

Everything is compared with itself: each service, each log pattern, each call between services and
each deploy, before and after the trouble began. The result is a set of findings a person could
check, and it feeds three places: the agent's first message, the commit ranking, and the verdict
that is given when no model is available.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from .changes import ChangeEvent
from .gitctx import GitRepo
from .logs import LogChange, log_changes
from .models import Alert, CommitCandidate
from .rca import (Change, Suspect, kind_of, localise, log_evidence, metric_change, onset_from_series,
                  trace_changes)
from .stacktrace import CodeSite, sites
from .store import MINUTE, Telemetry
from .traces import TraceStats

BEFORE = 60 * 60.0              # how much of normal to compare with, in seconds
AFTER = 30 * 60.0               # and how much of the trouble
GUARD = 120.0                   # just before the onset: neither normal nor not, as onsets are estimates
LOG_MEMORY = 24 * 3600.0        # an error seen yesterday is not new today
CHANGES_BACK = 7 * 86400.0
NOTABLE = 0.3                   # changes weaker than this are not kept
SILENT_AFTER = 5 * 60.0         # traces and logs are counted up to three minutes late
TELLING = 1.6                   # and it takes this much to call a deploy bad (a shift of 4 sigma)

# Made from traces and logs, which are read directly here; counting them again would be double.
_DERIVED = re.compile(r"^(?:trace_|log_errors)")
_FULL = re.compile(r"satur|util|usage|used|percent|pct|ratio|fill", re.I)
_LIMITED = re.compile(r"disk|fs|filesystem|volume|inode|mem|heap|pool|connection|cpu|quota|thread|descriptor|fd", re.I)


@dataclass
class Evidence:
    changes: list[Change]
    calls: dict[str, list[str]]
    logs: list[LogChange]
    services: list[str]
    have: dict[str, bool]               # which kinds of telemetry there were at all
    silent: dict[str, float] = field(default_factory=dict)      # stopped sending anything -> when


@dataclass
class DeployEffect:
    """One deploy, and whether its service got worse from that moment."""

    change: ChangeEvent
    verdict: str                        # worse | no change | too soon
    evidence: list[str] = field(default_factory=list)


@dataclass
class Findings:
    onset: datetime
    until: datetime
    suspects: list[Suspect]
    evidence: Evidence
    changes: list[ChangeEvent]          # newest first
    deploys: list[DeployEffect]
    signs: list[str]                    # silences, surges in traffic, and limits that were hit
    code: list[CodeSite] = field(default_factory=list)      # where stack traces point

    @property
    def minutes(self) -> float:
        return (self.until - self.onset).total_seconds() / 60

    def service_odds(self) -> dict[str, float]:
        return {s.service: s.probability for s in self.suspects}

    def to_dict(self) -> dict[str, Any]:
        return {
            "onset": self.onset.isoformat(), "until": self.until.isoformat(),
            "telemetry": self.evidence.have,
            "suspects": [{"service": s.service, "probability": round(s.probability, 3), "kind": s.kind,
                          "evidence": [show_change(c) for c in s.changes[:4]]} for s in self.suspects[:5]],
            "log_changes": [show_log(c) for c in self.evidence.logs[:8]],
            "deploys": [{"id": d.change.id, "what": d.change.line, "verdict": d.verdict, "evidence": d.evidence}
                        for d in self.deploys[:8]],
            "changes": [c.line for c in self.changes[:15]],
            "signs": self.signs,
            "code": [{"path": s.path, "line": s.line, "function": s.function, "sha": s.sha} for s in self.code],
        }


# ------------------------------------------------------------------------- gathering


def went_silent(store: Telemetry, start: float, onset: float, until: float) -> dict[str, float]:
    """Services that reported steadily and then not at all since the onset, while others went on.
    A crashed service sends no bad numbers; it sends none. When most of them go quiet at once it is
    the collector that broke, not they."""
    if until - onset < SILENT_AFTER:
        return {}
    before, since = store.heard(start, onset), store.heard(onset, until)
    steady = {s: last for s, (n, first, last) in before.items()
              if n >= 20 and n >= 0.8 * ((last - first) / MINUTE + 1) and onset - last <= 10 * MINUTE}
    gone = {s: last + MINUTE for s, last in steady.items() if s not in since}
    return gone if len(gone) <= len(steady) / 2 else {}


def collect(store: Telemetry, onset: float, until: float, before: float = BEFORE,
            services: list[str] | None = None, log_memory: float = LOG_MEMORY, guard: float = 0.0) -> Evidence:
    """Everything that is different since `onset`."""
    start = onset - before
    names = services if services is not None else store.services()
    changes: list[Change] = []
    metrics = False
    for service in names:
        for metric in store.metrics(service):
            if _DERIVED.search(metric):
                continue
            metrics = True
            c = metric_change(service, metric, store.series(service, metric, start, until), onset, until, guard)
            if c and max(c.strength, c.peak) > NOTABLE:
                changes.append(c)
    old, new = store.trace_stats(start, onset - guard), store.trace_stats(onset, until)
    minutes = max((until - onset) / 60, 1.0)
    if old.work:
        changes += [c for c in trace_changes(old, new, (before - guard) / 60, minutes) if c.service in set(names)]
    silent = went_silent(store, start, onset, until)
    for name in set(silent) & set(names):
        # As bad as errors get, on the two things that are certainly true of it.
        for kind in ("errors", "traffic"):
            changes.append(Change(name, kind, "stopped sending any telemetry", 1.0, 0.0, 6.0, "metric", 6.0))
    together = TraceStats()
    together.merge(old)
    together.merge(new)
    logs: list[LogChange] = []
    only = services[0] if services and len(services) == 1 else None
    counts, patterns, minutes_before = store.log_counts(onset - log_memory, onset, until, only, guard)
    if counts:
        logs = [c for c in log_changes(counts, patterns, minutes_before, minutes) if c.service in set(names)]
        changes += log_evidence(logs, names)
    return Evidence(changes, together.dependencies(), logs, list(names),
                    {"metrics": metrics, "logs": bool(counts), "traces": bool(together.work)}, silent)


def deploy_effect(store: Telemetry, change: ChangeEvent, until: float) -> DeployEffect:
    """Did this service get worse when this version arrived? Errors that were already there, and
    ones that came and went, do not count against it."""
    # The minute it landed in belongs to both versions, so judging starts with the next one.
    landed = (math.floor(change.at.timestamp() / MINUTE) + 1) * MINUTE
    until = min(until, landed + 2 * AFTER)
    if until - landed < 3 * MINUTE:
        return DeployEffect(change, "too soon")
    found = collect(store, landed, until, services=[change.service])
    worse = []
    for c in found.changes:
        if c.source == "log":
            continue
        if c.kind in ("errors", "latency", "restarts", "own_time", "origin_errors") and c.strength >= TELLING:
            worse.append((c.strength, show_change(c)))
    for c in found.logs:
        if c.level == "error" and c.kind == "new" and c.count >= 3 and _lasting(store, change.service, c, landed, until):
            worse.append((c.score, f"new error: {c.pattern[:160]} ({c.count} times)"))
    worse.sort(key=lambda w: -w[0])
    return DeployEffect(change, "worse" if worse else "no change", [w for _, w in worse[:4]])


def _lasting(store: Telemetry, service: str, c: LogChange, start: float, until: float) -> bool:
    """Seen in the second half of the window too, so not just a wobble while it restarted."""
    if until - start < 10 * MINUTE:
        return True
    halfway = (start + until) / 2
    later, patterns, _ = store.log_counts(halfway, halfway, until, service)
    return any(patterns[p].text == c.pattern for _, p in later)


def signs_of_load(store: Telemetry, onset: float, until: float, services: list[str]) -> list[str]:
    """Causes that are not changes anybody made: more traffic than usual, and limits reached."""
    out = []
    for service in services:
        for metric in store.metrics(service):
            _, before = store.series(service, metric, onset - BEFORE, onset)
            _, after = store.series(service, metric, onset, until)
            if len(before) < 5 or len(after) < 3:
                continue
            normal, now = sorted(before)[len(before) // 2], sorted(after)[len(after) // 2]
            if kind_of(metric) == "traffic" and normal > 0 and now >= 1.5 * normal:
                out.append(f"{service} {metric} rose {now / normal:.1f}x ({normal:,.4g} to {now:,.4g})")
            elif _FULL.search(metric) and _LIMITED.search(metric):
                top, was = max(after), max(before)
                full = 95.0 if max(top, was) > 1.5 else 0.95
                if full <= top <= full / 0.95 * 1.02 and was < full:
                    out.append(f"{service} {metric} reached its limit ({normal:,.3g} to {top:,.3g})")
    return out


def onset_of(store: Telemetry, alert: Alert, now: datetime, topology: dict) -> datetime:
    """When it really began. An alert fires once a rule has held for a while, so the metrics of the
    service and of what it calls are asked which minute they changed in. If they do not say, or say
    something implausible, the alert's own time stands."""
    if alert.source in ("incidentpilot-watch", "incidentpilot-silence"):
        return alert.started_at                 # the detector has already worked this out
    fired = alert.started_at.timestamp()
    back = 60 * min(max(45.0, alert.metrics.get("onset_range_minutes", 0.0)), 1440.0)
    end = min(now.timestamp(), fired + AFTER)
    near = {alert.service, *topology.get("services", {}).get(alert.service, {}).get("depends_on", [])}
    series = {(s, m): store.series(s, m, fired - back - 1800, end)
              for s in near & set(store.services()) for m in store.metrics(s)}
    at = onset_from_series(series, fired - back - 1800, end, step=float(MINUTE))
    if at is None or not fired - back <= at <= fired + 2 * MINUTE:
        return alert.started_at
    return datetime.fromtimestamp(at, tz=timezone.utc)


def investigate(store: Telemetry, onset: datetime, now: datetime, repo: GitRepo | None = None,
                before: float = BEFORE) -> Findings | None:
    """Findings for trouble that began at `onset`, or None when no telemetry covers it."""
    start = math.floor(onset.timestamp() / MINUTE) * MINUTE
    until = min(now.timestamp(), start + AFTER)
    if until - start < MINUTE:
        return None
    evidence = collect(store, start, until, before, guard=GUARD)
    changes = store.changes(start - CHANGES_BACK, until)
    if not evidence.changes and not changes:
        return None
    suspects = localise(evidence.changes, evidence.services, evidence.calls) if evidence.changes else []
    leading = {s.service for s in suspects[:5]}
    recent = [c for c in changes if c.kind in ("deploy", "rollback") and c.service
              and start - 86400 <= c.at.timestamp() <= start + 5 * MINUTE]
    recent.sort(key=lambda c: (c.service not in leading, -c.at.timestamp()))
    effects = [deploy_effect(store, c, until) for c in recent[:12]]
    effects.sort(key=lambda e: (e.verdict != "worse", -e.change.at.timestamp()))
    code: list[CodeSite] = []
    if repo is not None:
        rank = {s.service: i for i, s in enumerate(suspects)}
        for c in sorted((c for c in evidence.logs if c.level == "error" and c.kind != "quiet"),
                        key=lambda c: (rank.get(c.service, 99) > 2, -c.score))[:5]:
            code += [s for s in sites(repo, c.example) if s not in code]
    return Findings(onset=datetime.fromtimestamp(start, tz=timezone.utc),
                    until=datetime.fromtimestamp(until, tz=timezone.utc), suspects=suspects,
                    evidence=evidence, changes=changes, deploys=effects,
                    signs=[f"{s} stopped sending anything at {datetime.fromtimestamp(t, tz=timezone.utc):%H:%M}"
                           for s, t in evidence.silent.items()]
                    + signs_of_load(store, start, until, evidence.services), code=code[:10])


# ------------------------------------------------------------------ weighing commits

# How much likelier the evidence makes a commit. Set by hand: there is no public collection of
# incidents that has both telemetry and the guilty commit to fit them on. They only need to be the
# right way round and not extreme, because the agent reads the diffs afterwards.
SAME_LINE, SAME_FILE, SAME_FOLDER = 40.0, 8.0, 2.0
DEPLOY_WORSE, DEPLOY_CLEAN = 8.0, 0.3


def weigh(commits: list[CommitCandidate], found: Findings, topology: dict) -> dict[str, tuple[float, list[str]]]:
    """sha -> (how much likelier the telemetry makes it, why)."""
    verdicts = {d.change.id: d for d in found.deploys}
    failing = found.code[0].depth if found.code else 0
    services = topology.get("services", {})
    odds = found.service_odds()
    even = 1.0 / max(len(odds), 1)
    out = {}
    for c in commits:
        ratio, why = 1.0, []
        best = 1.0
        for s in found.code:
            near = 1.0 if s.depth == failing else 0.5       # a caller further up is weaker evidence
            files = set(c.files)
            if s.sha and c.sha.startswith(s.sha):
                hit, note = SAME_LINE, f"last changed {s.path}:{s.line}, which is in the stack trace"
            elif s.path in files:
                hit, note = SAME_FILE, f"changes {s.path}, which is in the stack trace"
            elif any(f.rsplit("/", 1)[0] == s.path.rsplit("/", 1)[0] for f in files if "/" in f and "/" in s.path):
                hit, note = SAME_FOLDER, f"changes the folder of {s.path}, which is in the stack trace"
            else:
                continue
            if 1 + (hit - 1) * near > best:
                best, why = 1 + (hit - 1) * near, [note]
        ratio *= best
        effect = verdicts.get(c.deploy_id)
        if effect and effect.verdict != "too soon":
            if effect.verdict == "worse":
                ratio *= DEPLOY_WORSE
                why.append(f"shipped in {effect.change.id}, after which {effect.change.service} got worse")
            else:
                ratio *= DEPLOY_CLEAN
                why.append(f"shipped in {effect.change.id}, after which nothing changed on {effect.change.service}")
        # Where the trouble seems to be. Within 10x either way: the map from paths to services
        # can have holes.
        owned = [s for s in c.services if s in odds]
        if owned and services:
            likelier = max(odds[s] for s in owned) / even
            ratio *= min(max(likelier, 0.1), 10.0)
            if likelier >= 2:
                lead = max(owned, key=odds.get)
                why.append(f"changes {lead}, where the telemetry puts the trouble ({odds[lead]:.0%})")
        out[c.sha] = (ratio, why)
    return out


# ------------------------------------------------------------------------- in words


def _number(v: float) -> str:
    return f"{v:,.0f}" if abs(v) >= 1000 else f"{v:.3g}"


def show_change(c: Change) -> str:
    if c.what.startswith("stopped sending"):
        return c.what
    size = "slightly" if c.strength < 1.6 else "clearly" if c.strength < 3 else "far"
    if c.source == "log":
        return f"log {'silence' if c.kind == 'silence' else 'surge'}: {c.what[:140]} ({_number(c.before)} to {_number(c.after)} a minute)"
    if c.strength <= NOTABLE:
        return f"{c.what} spiked, but is typically {_number(c.after)} (normally {_number(c.before)})"
    return f"{c.what} went from {_number(c.before)} to {_number(c.after)} ({size} outside its normal range)"


def show_log(c: LogChange) -> str:
    began = datetime.fromtimestamp(c.first_seen, tz=timezone.utc)
    if c.kind == "new":
        return f"[{c.service}] {c.level}, never seen before: {c.pattern[:200]} ({c.count} times since {began:%H:%M:%S})"
    if c.kind == "surging":
        return (f"[{c.service}] {c.level}, surging: {c.pattern[:200]} "
                f"({_number(c.before_per_min)} to {_number(c.after_per_min)} a minute)")
    return (f"[{c.service}] {c.level}, gone quiet: {c.pattern[:200]} "
            f"({_number(c.before_per_min)} to {_number(c.after_per_min)} a minute)")


def in_words(found: Findings, suspects: int = 5) -> str:
    """The findings as the agent and the report get them."""
    have = [k for k, v in found.evidence.have.items() if v]
    lines = [f"Compared {found.minutes:.0f} min since {found.onset:%Y-%m-%d %H:%M} UTC with the time before it. "
             f"Telemetry available: {', '.join(have) or 'none'}."]
    if found.suspects:
        lines.append("\nWhere it seems to start (probability over all services; the kind is a guess):")
        for s in found.suspects[:suspects]:
            lines.append(f"- {s.service}: {s.probability:.0%}, looks like {s.kind}")
            lines += [f"    {show_change(c)}" for c in s.changes[:4]]
    if found.evidence.logs:
        lines.append("\nLog patterns that changed:")
        lines += [f"- {show_log(c)}" for c in found.evidence.logs[:8]]
    if found.signs:
        lines.append("\nLoad and limits:")
        lines += [f"- {s}" for s in found.signs[:8]]
    if found.deploys:
        lines.append("\nDeploys in the day before it began:")
        for d in found.deploys:
            lines.append(f"- {d.change.line} -> {d.verdict}")
            lines += [f"    {e}" for e in d.evidence]
    other = [c for c in found.changes if c.kind not in ("deploy", "rollback")
             and c.at >= found.onset - timedelta(days=1)]
    if other:
        lines.append("\nOther changes in the day before it began:")
        lines += [f"- {c.line}" for c in other[:12]]
    if found.code:
        lines.append("\nWhere stack traces point in this repository:")
        lines += [f"- {s.path}:{s.line} {s.function} (line last changed by {(s.sha or 'unknown')[:10]})"
                  for s in found.code[:5]]
    return "\n".join(lines)
