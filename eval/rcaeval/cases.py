"""Read RCAEval cases straight from the downloaded archives, through the product's own code.

A case is one failure injected into a running system. This turns its files into exactly what the
live service would have collected: metric points, log pattern counts and trace totals.
"""

from __future__ import annotations

import bisect
import csv
import hashlib
import inspect
import io
import json
import math
import re
import sqlite3
import sys
import zipfile
import zlib
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, fields
from functools import lru_cache
from operator import attrgetter
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "src"))

from incidentpilot import logs, rca, traces  # noqa: E402
from incidentpilot.logs import PatternMiner, log_changes, parse_line  # noqa: E402
from incidentpilot.rca import (Change, log_evidence, metric_change, onset_from_series,  # noqa: E402
                               trace_changes)
from incidentpilot.traces import PeerGuesser, Span, TraceStats  # noqa: E402

DATA = HERE / "data"
DEV = ("RE1-OB", "RE1-SS", "RE2-OB", "RE2-SS", "RE3-OB", "RE3-SS")
HELD_OUT = ("RE1-TT", "RE2-TT", "RE3-TT")           # one system, five times larger, scored once
BEFORE = AFTER = 600.0          # seconds either side of the start, as every published method gets
GUARD = 60.0                    # left out before a start that was estimated rather than given

csv.field_size_limit(2 ** 31 - 1)


@dataclass(frozen=True)
class Case:
    suite: str
    folder: str                 # e.g. RE2-OB/cartservice_cpu/1

    @property
    def service(self) -> str:
        return self.folder.split("/")[1].rsplit("_", 1)[0]

    @property
    def fault(self) -> str:
        return self.folder.split("/")[1].rsplit("_", 1)[1]


@dataclass
class Evidence:
    """Everything the root-cause step is given for one case."""

    case: Case
    onset: float
    services: list[str]
    views: dict[str, list[Change]]
    calls: dict[str, list[str]]
    baro: list[str]             # the BARO method's ranking of services, for comparison
    own_onset: float | None = None


@lru_cache(maxsize=4)
def _archive(suite: str) -> zipfile.ZipFile:
    return zipfile.ZipFile(DATA / f"{suite}.zip")


def cases(suite: str) -> list[Case]:
    names = _archive(suite).namelist()
    return [Case(suite, n.rsplit("/", 1)[0]) for n in sorted(names)
            if re.search(r"/\d+/inject_time\.txt$", n) and "__MACOSX" not in n]


def _open(case: Case, *names: str):
    z = _archive(case.suite)
    have = set(z.namelist())
    for name in names:
        path = f"{case.folder}/{name}"
        if path in have:
            return io.TextIOWrapper(z.open(path), encoding="utf-8", errors="replace", newline="")
    return None


def read_metrics(case: Case) -> dict[tuple[str, str], tuple[list[float], list[float]]]:
    """The benchmark's own standard metric file, which is what other methods are given."""
    with _open(case, "simple_metrics.csv", "simple_data.csv", "data.csv") as f:
        rows = csv.reader(f)
        header = next(rows)
        at = header.index("time")
        columns = list(zip(*(r for r in rows if len(r) == len(header) and r[at])))
    times = [float(t) for t in columns[at]]
    out = {}
    for name, column in zip(header, columns):
        service, _, metric = name.partition("_")
        if metric and service != "time":
            out[service, metric] = (times, [float(v) if v else float("nan") for v in column])
    return out


def _since(points, start: float):
    times, values = points
    i = bisect.bisect_left(times, start)
    return times[i:], values[i:]


def baro(series, onset: float, until: float) -> list[str]:
    """BARO's scorer (Pham et al., FSE 2024), following the published harness step by step: drop
    the median latency, fill gaps forward and then with zero, drop anything constant on either
    side, scale by the normal median and interquartile range, take the largest rise, rank."""
    scored = []
    # The published harness shows methods only the application's own services on Train Ticket. An
    # idle database's disk counter, with no spread at all, would otherwise come first every time,
    # as it does on the other two systems.
    ours = any(s.startswith("ts-") for s, _ in series)
    for (service, metric), (times, values) in series.items():
        if metric.endswith("latency-50") or (ours and not service.startswith("ts-")):
            continue
        last, before, after = float("nan"), [], []
        for t, v in zip(times, values):
            last = v if math.isfinite(v) else last
            filled = last if last == last else 0.0
            if metric == "mem":
                filled /= 1e6
            if onset - BEFORE <= t < onset:
                before.append(filled)
            elif onset <= t < until:
                after.append(filled)
        if len(before) < 2 or not after or min(before) == max(before) or min(after) == max(after):
            continue
        before.sort()

        def q(p):
            at = p * (len(before) - 1)
            i = int(at)
            return before[i] + (before[min(i + 1, len(before) - 1)] - before[i]) * (at - i)
        spread = q(0.75) - q(0.25)
        scored.append(((max(after) - q(0.5)) / (spread if spread > 1e-14 else 1.0), service))
    scored.sort(key=lambda s: -s[0])
    return list(dict.fromkeys(fold(s) for _, s in scored))


def fold(service: str) -> str:
    """The benchmark counts a database under the service that owns it."""
    return service.replace("-db", "")


def _read_logs(case: Case, first: float, last: float) -> tuple[list[tuple[float, str, int]], PatternMiner]:
    """(when, service, pattern) for every line between these times."""
    f, miner, seen = _open(case, "logs.csv"), PatternMiner(), []
    if f is None:
        return seen, miner
    with f:
        rows = csv.reader(f)
        header = next(rows)
        at_t, at_c, at_m = (header.index(k) for k in ("timestamp", "container_name", "message"))
        for row in rows:
            if len(row) <= max(at_t, at_c, at_m):
                continue
            try:
                t = float(row[at_t]) / 1e9
            except ValueError:
                continue
            if first <= t < last:
                level, text = parse_line(row[at_m])
                seen.append((t, row[at_c], miner.add(text, level)))
    return seen, miner


def _log_changes(seen, miner: PatternMiner, onsets: dict[float, float], services: set[str]) -> list[list[Change]]:
    """What changed in the logs, as seen from each of these start times (and guard periods)."""
    out = []
    for onset, guard in onsets.items():
        counts, earliest = {}, onset - guard
        for t, service, pattern in seen:
            if onset - BEFORE <= t < onset + AFTER and not onset - guard <= t < onset:
                earliest = min(earliest, t)
                b, a, began = counts.get((service, pattern), (0, 0, 0.0))
                counts[service, pattern] = (b + 1, a, began) if t < onset else (b, a + 1, began or t)
        found = log_changes(counts, miner.patterns, max((onset - guard - earliest) / 60, 1.0), AFTER / 60)
        out.append([c for c in log_evidence(found, services) if c.service in services])
    return out


_FAILED_HTTP = re.compile(r"^[45]\d\d")


def _failed(code: str) -> bool:
    """gRPC statuses are small numbers with 0 for success; HTTP ones have three digits."""
    if not code:
        return False
    if _FAILED_HTTP.match(code):
        return True
    try:
        return 0 < float(code) < 100
    except ValueError:
        return False


def _read_traces(case: Case, first: float, last: float) -> dict[str, list[Span]]:
    f, whole = _open(case, "traces.csv"), {}
    if f is None:
        return whole
    with f:
        rows = csv.reader(f)
        header = next(rows, None)
        if not header:
            return whole
        at = {k: header.index(k) for k in ("traceID", "spanID", "parentSpanID", "serviceName",
                                           "operationName", "startTime", "duration", "statusCode")}
        for row in rows:
            if len(row) < len(header):
                continue
            t = float(row[at["startTime"]]) / 1e6
            if first <= t < last:
                span = Span(row[at["traceID"]], row[at["spanID"]], row[at["parentSpanID"]],
                            row[at["serviceName"]], row[at["operationName"]], t,
                            float(row[at["duration"]] or 0) / 1000, _failed(row[at["statusCode"]]))
                whole.setdefault(span.trace_id, []).append(span)
    return whole


def _failures(seen, miner: PatternMiner, whole: dict[str, list[Span]], start: float, end: float):
    """Error lines, and the share of spans that failed, over time: what the product derives from logs
    and traces (`Store.derived_metrics`) and dates an outage with, beside the metrics."""
    step, lines, spans = 15, {}, {}
    cells = range(int(start // step), int(end // step))
    for t, service, pattern in seen:
        count = lines.setdefault(service, dict.fromkeys(cells, 0))
        if int(t // step) in count and miner.patterns[pattern].level == "error":
            count[int(t // step)] += 1
    for s in (s for trace in whole.values() for s in trace):
        n = spans.setdefault(s.service, {}).setdefault(int(s.start // step), [0, 0])
        n[0] += 1
        n[1] += s.error
    out = {(s, "log_errors_per_min"): ([k * step for k in c], list(c.values())) for s, c in lines.items()}
    for s, c in spans.items():
        rows = sorted((k * step, bad / n) for k, (n, bad) in c.items() if k in cells)
        out[s, "trace_error_rate"] = ([t for t, _ in rows], [v for _, v in rows])
    return out


def _trace_changes(whole: dict[str, list[Span]], onsets: dict[float, float],
                   services: set[str]) -> tuple[list[list[Change]], dict[str, list[str]]]:
    if not whole:
        return [[] for _ in onsets], {}
    guess, out, calls = PeerGuesser(services), [], TraceStats()
    for onset, guard in onsets.items():
        old, new, earliest = TraceStats(), TraceStats(), onset - guard
        for spans in whole.values():
            began = min(s.start for s in spans)
            if onset - BEFORE <= began < onset - guard:
                old.add_trace(spans, guess)
                earliest = min(earliest, began)
            elif onset <= began < onset + AFTER:
                new.add_trace(spans, guess)
        if not old.traces:
            out.append([])
            continue
        if not calls.calls:
            calls.merge(old)
            calls.merge(new)
        out.append(trace_changes(old, new, max((onset - guard - earliest) / 60, 1.0), AFTER / 60))
    return out, calls.dependencies()


def _metric_changes(series, onset: float, guard: float = 0.0) -> list[Change]:
    out = []
    for (service, metric), points in series.items():
        c = metric_change(service, metric, _since(points, onset - BEFORE), onset, onset + AFTER, guard)
        if c and max(c.strength, c.peak) > 0.3:
            out.append(c)
    return out


def _by_minute(points):
    """The same series as the product stores it: one average a minute."""
    cells: dict[int, list[float]] = {}
    for t, v in zip(*points):
        if math.isfinite(v):
            cells.setdefault(int(t) // 60 * 60, []).append(v)
    return [float(t) for t in cells], [sum(v) / len(v) for v in cells.values()]


def evidence(case: Case) -> Evidence:
    """Three views of one case. `given` starts at the true injection time, which is what the
    benchmark gives everybody. `own` starts where the metrics themselves say the trouble began.
    `minute` is `given` with metrics averaged by the minute, as a real collector would have them."""
    with _open(case, "inject_time.txt") as f:
        onset = float(f.read().strip())
    series = read_metrics(case)
    services = {s for s, _ in series}
    seen, miner = _read_logs(case, onset - 2 * BEFORE, onset + 2 * AFTER)
    whole = _read_traces(case, onset - 2 * BEFORE, onset + 2 * AFTER)
    failures = _failures(seen, miner, whole, onset - BEFORE, onset + AFTER)
    own = onset_from_series({**series, **failures}, onset - BEFORE, onset + AFTER)
    onsets = {onset: 0.0} | ({own: GUARD} if own is not None else {})
    traced, calls = _trace_changes(whole, onsets, services)
    logged = _log_changes(seen, miner, onsets, services)
    minutes = {k: _by_minute(p) for k, p in series.items()}
    views = {"given": _metric_changes(series, onset) + traced[0] + logged[0],
             "minute": _metric_changes(minutes, onset // 60 * 60) + traced[0] + logged[0]}
    if own is not None:
        views["own"] = _metric_changes(series, own, GUARD) + traced[-1] + logged[-1]
    services |= {c.service for v in views.values() for c in v}
    return Evidence(case, onset, sorted(services), views, calls, baro(series, onset, onset + AFTER), own)


# Reading a case takes seconds, so what was read is kept -- under a name that changes whenever the
# code that reads it does.
_READERS = (Path(__file__).read_text(encoding="utf-8"), Path(logs.__file__).read_text(encoding="utf-8"),
            Path(traces.__file__).read_text(encoding="utf-8"),
            *map(inspect.getsource, (metric_change, trace_changes, log_evidence, rca._addressed, rca._slower, rca._best_split, rca.Change, onset_from_series)),
            str((rca._KINDS, rca._FLOOR, rca._ABSOLUTE, rca._RELAYED, rca.FAILURE_VOTES)))
VERSION = hashlib.sha1("".join(_READERS).encode()).hexdigest()[:10]
CACHE = ROOT / "eval" / "results" / "cache" / "rcaeval.db"
_ROW = attrgetter(*(f.name for f in fields(Change)))


def _pack(e: Evidence) -> bytes:
    body = {"onset": e.onset, "services": e.services, "calls": e.calls, "baro": e.baro, "own_onset": e.own_onset,
            "views": {k: [_ROW(c) for c in v] for k, v in e.views.items()}}
    return zlib.compress(json.dumps(body).encode(), 3)


def _unpack(case: Case, blob: bytes) -> Evidence:
    body = json.loads(zlib.decompress(blob))
    body["views"] = {k: [Change(*c) for c in v] for k, v in body["views"].items()}
    return Evidence(case=case, **body)


def read_all(wanted: list[Case], workers: int) -> list[Evidence]:
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(CACHE)
    db.execute("CREATE TABLE IF NOT EXISTS evidence (folder TEXT PRIMARY KEY, version TEXT, body BLOB)")
    have = {f: b for f, b in db.execute("SELECT folder, body FROM evidence WHERE version = ?", (VERSION,))}
    out = {c: _unpack(c, have[c.folder]) for c in wanted if c.folder in have}
    missing = [c for c in wanted if c not in out]
    if missing:
        with ProcessPoolExecutor(workers) as pool:
            for case, found in zip(missing, pool.map(evidence, missing, chunksize=1)):
                out[case] = found
                with db:
                    db.execute("INSERT OR REPLACE INTO evidence VALUES (?, ?, ?)", (case.folder, VERSION, _pack(found)))
    db.close()
    return [out[c] for c in wanted]
