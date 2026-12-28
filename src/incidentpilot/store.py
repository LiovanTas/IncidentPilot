"""Telemetry on disk: metrics, logs, traces and changes, in one SQLite file.

Everything is summarised on the way in, because an investigation asks "what changed", not "show me
every line". Metrics are one point a minute. Logs are counted by pattern and minute, and only some
of the lines themselves are kept. Traces become per-minute totals for each service and each call
between services, and only failed, slow and a few ordinary traces are kept whole. That is what
makes days of history affordable on one machine.

`Telemetry` is the reading side. The detector, the root-cause step and the agent all go through it,
so another backend only has to answer the same questions.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Protocol

from .changes import ChangeEvent
from .logs import Pattern, PatternMiner, parse_line
from .models import parse_ts
from .redact import redact
from .traces import Dist, PeerGuesser, Span, TraceStats

log = logging.getLogger("incidentpilot.store")

MINUTE = 60
LINES_PER_MINUTE = {"error": 30, "warn": 10, "info": 3, "debug": 1}     # kept, per pattern
TRACE_IDLE = 15.0               # a trace is complete when nothing has been added for this long
TRACE_OPEN = 20_000             # traces being assembled at once
KEEP_ONE_IN = 50                # ordinary traces kept whole, besides failed and slow ones
SLOW_MS = 1000.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS series (id INTEGER PRIMARY KEY, service TEXT, metric TEXT, UNIQUE(service, metric));
CREATE TABLE IF NOT EXISTS points (series INTEGER, t INTEGER, sum REAL, n INTEGER, PRIMARY KEY (series, t)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS patterns (id INTEGER PRIMARY KEY, level TEXT, tokens TEXT, example TEXT);
CREATE TABLE IF NOT EXISTS log_counts (service TEXT, pattern INTEGER, t INTEGER, n INTEGER,
    PRIMARY KEY (t, service, pattern)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS lines (id INTEGER PRIMARY KEY, t REAL, service TEXT, level TEXT, pattern INTEGER,
    trace TEXT, message TEXT);
CREATE INDEX IF NOT EXISTS lines_when ON lines (service, t);
CREATE INDEX IF NOT EXISTS lines_trace ON lines (trace) WHERE trace <> '';
CREATE TABLE IF NOT EXISTS calls (t INTEGER, caller TEXT, callee TEXT, calls INTEGER, errors INTEGER,
    total TEXT, wire TEXT, PRIMARY KEY (t, caller, callee)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS work (t INTEGER, service TEXT, requests INTEGER, errors INTEGER, own TEXT,
    PRIMARY KEY (t, service)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS spans (trace TEXT, span TEXT, parent TEXT, service TEXT, operation TEXT, t REAL,
    ms REAL, error INTEGER, peer TEXT, PRIMARY KEY (trace, span)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS spans_when ON spans (service, t);
CREATE TABLE IF NOT EXISTS changes (id TEXT PRIMARY KEY, t REAL, service TEXT, body TEXT) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS changes_when ON changes (t);
"""


@dataclass
class LogLine:
    at: float
    service: str
    level: str
    message: str
    trace_id: str = ""


class Telemetry(Protocol):
    """What an investigation can ask. Times are epoch seconds, and every range is [start, end)."""

    def services(self) -> list[str]: ...
    def metrics(self, service: str) -> list[str]: ...
    def series(self, service: str, metric: str, start: float, end: float) -> tuple[list[float], list[float]]: ...
    def heard(self, start: float, end: float) -> dict[str, tuple[int, float, float]]: ...
    def log_counts(self, start: float, onset: float, end: float, service: str | None = None,
                   guard: float = 0.0) -> tuple[dict, dict[int, Pattern], float]: ...
    def search_logs(self, start: float, end: float, service: str | None = None, text: str = "",
                    level: str | None = None, trace_id: str = "", limit: int = 50) -> list[LogLine]: ...
    def trace_stats(self, start: float, end: float) -> TraceStats: ...
    def dependencies(self, start: float, end: float) -> dict[str, list[str]]: ...
    def find_traces(self, start: float, end: float, service: str | None = None, errors_only: bool = False,
                    limit: int = 5) -> list[list[Span]]: ...
    def changes(self, start: float, end: float, service: str | None = None) -> list[ChangeEvent]: ...


def _pack(d: Dist) -> str:
    return json.dumps(d.buckets, separators=(",", ":"))


def _unpack(text: str) -> Dist:
    return Dist({int(k): v for k, v in json.loads(text).items()})


class Store:
    """The built-in backend. Safe to share between threads."""

    def __init__(self, path: Path | str):
        self.path = str(path)
        if self.path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._lock = threading.RLock()
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(_SCHEMA)
        self._series = {(s, m): i for i, s, m in self._db.execute("SELECT id, service, metric FROM series")}
        self._miner = PatternMiner()
        for pid, level, tokens, example in self._db.execute("SELECT id, level, tokens, example FROM patterns ORDER BY id"):
            self._restore(Pattern(pid, json.loads(tokens), level, example))
        self._kept: dict[tuple[str, int, int], int] = {}
        self._open: OrderedDict[str, tuple[float, list[Span]]] = OrderedDict()
        self._seen = 0
        self._guess = PeerGuesser(())
        self._guess_for: frozenset[str] = frozenset()

    def close(self) -> None:
        with self._lock:
            self.finish_traces(force=True)
            self._db.close()

    def _restore(self, p: Pattern) -> None:
        self._miner.patterns[p.id] = p
        head = p.tokens[0] if not any(c.isdigit() or c == "*" for c in p.tokens[0]) else "<*>"
        self._miner._groups.setdefault((len(p.tokens), f"{p.level} {head}"), []).append(p)

    def _write(self, statements: Iterable[tuple[str, list]]) -> None:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                for sql, rows in statements:
                    if rows:
                        self._db.executemany(sql, rows)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def _read(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    # ------------------------------------------------------------------ writing

    def add_metrics(self, samples: Iterable[tuple[str, str, datetime, float]]) -> None:
        totals: dict[tuple[int, int], list[float]] = {}
        with self._lock:
            for service, metric, when, value in samples:
                key = (service, metric)
                if key not in self._series:
                    cur = self._db.execute("INSERT INTO series (service, metric) VALUES (?, ?)", key)
                    self._series[key] = cur.lastrowid
                slot = totals.setdefault((self._series[key], int(when.timestamp()) // MINUTE * MINUTE), [0.0, 0])
                slot[0] += value
                slot[1] += 1
            self._write([("INSERT INTO points VALUES (?, ?, ?, ?) ON CONFLICT DO UPDATE SET "
                          "sum = sum + excluded.sum, n = n + excluded.n",
                          [(s, t, total, n) for (s, t), (total, n) in totals.items()])])

    def add_logs(self, lines: Iterable[tuple[str, float, str, str | None, str]]) -> int:
        """(service, epoch seconds, raw line, level or None, trace id). Returns how many were new
        patterns, which is worth knowing by itself."""
        counts: dict[tuple[int, str, int], int] = {}
        kept, before, touched = [], len(self._miner.patterns), set()
        with self._lock:
            for service, at, raw, level, trace in lines:
                level, message = parse_line(raw, level)
                message = redact(message)
                pid = self._miner.add(message, level)
                minute = int(at) // MINUTE * MINUTE
                counts[minute, service, pid] = counts.get((minute, service, pid), 0) + 1
                touched.add(pid)
                slot = (service, pid, minute)
                n = self._kept.get(slot, 0)
                if n < LINES_PER_MINUTE.get(level, 3):
                    self._kept[slot] = n + 1
                    kept.append((at, service, level, pid, trace, message[:8000]))
            if len(self._kept) > 50_000:
                self._kept.clear()
            patterns = [self._miner.patterns[i] for i in touched]
            self._write([
                ("INSERT INTO log_counts (t, service, pattern, n) VALUES (?, ?, ?, ?) "
                 "ON CONFLICT DO UPDATE SET n = n + excluded.n", [(*k, n) for k, n in counts.items()]),
                ("INSERT INTO lines (t, service, level, pattern, trace, message) VALUES (?, ?, ?, ?, ?, ?)", kept),
                ("INSERT INTO patterns VALUES (?, ?, ?, ?) ON CONFLICT DO UPDATE SET tokens = excluded.tokens",
                 [(p.id, p.level, json.dumps(p.tokens), p.example) for p in patterns]),
            ])
            return len(self._miner.patterns) - before

    def add_spans(self, spans: Iterable[Span], now: float | None = None) -> None:
        """Spans arrive in any order and from many places; a trace is counted once it goes quiet."""
        now = time.monotonic() if now is None else now
        with self._lock:
            for s in spans:
                _, held = self._open.pop(s.trace_id, (0.0, []))
                held.append(s)
                self._open[s.trace_id] = (now, held)
            self.finish_traces(now)

    def finish_traces(self, now: float | None = None, force: bool = False) -> None:
        now = time.monotonic() if now is None else now
        with self._lock:
            ready = []
            while self._open:
                trace_id, (touched, spans) = next(iter(self._open.items()))
                if not force and now - touched < TRACE_IDLE and len(self._open) <= TRACE_OPEN:
                    break
                del self._open[trace_id]
                ready.append(spans)
            if ready:
                self._count_traces(ready)

    def _count_traces(self, traces: list[list[Span]]) -> None:
        names = frozenset({s.service for spans in traces for s in spans} | {s for s, _ in self._series})
        if not names <= self._guess_for:
            self._guess_for = names | self._guess_for
            self._guess = PeerGuesser(self._guess_for)
        by_minute: dict[int, TraceStats] = {}
        kept = []
        for spans in traces:
            minute = int(min(s.start for s in spans)) // MINUTE * MINUTE
            by_minute.setdefault(minute, TraceStats()).add_trace(spans, self._guess)
            self._seen += 1
            if any(s.error for s in spans) or max(s.duration_ms for s in spans) >= SLOW_MS \
                    or self._seen % KEEP_ONE_IN == 0:
                kept += [(s.trace_id, s.span_id, s.parent_id, s.service, redact(s.operation)[:300], s.start,
                          s.duration_ms, int(s.error), s.peer) for s in spans[:500]]
        calls, work = [], []
        for minute, stats in by_minute.items():
            old = self._stats("t = ?", (minute,))
            stats.merge(old)
            calls += [(minute, a, b, c.calls, c.errors, _pack(c.total), _pack(c.wire))
                      for (a, b), c in stats.calls.items()]
            work += [(minute, name, w.requests, w.errors, _pack(w.own)) for name, w in stats.work.items()]
        self._write([("INSERT OR REPLACE INTO calls VALUES (?, ?, ?, ?, ?, ?, ?)", calls),
                     ("INSERT OR REPLACE INTO work VALUES (?, ?, ?, ?, ?)", work),
                     ("INSERT OR IGNORE INTO spans VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", kept)])

    def add_change(self, change: ChangeEvent) -> None:
        change.title, change.detail = redact(change.title), redact(change.detail)
        self._write([("INSERT OR REPLACE INTO changes VALUES (?, ?, ?, ?)",
                      [(change.id, change.at.timestamp(), change.service, json.dumps(change.to_dict()))])])

    def prune(self, now: float, days: float, raw_days: float | None = None) -> None:
        """Forget what is older than `days`; raw lines and spans go sooner, at `raw_days`."""
        old, raw = now - days * 86400, now - (days if raw_days is None else raw_days) * 86400
        # Naming every series lets it seek instead of reading the whole table.
        self._write([("DELETE FROM points WHERE series IN (SELECT id FROM series) AND t < ?", [(old,)])])
        self._write([(f"DELETE FROM {table} WHERE t < ?", [(limit,)]) for table, limit in (
            ("log_counts", old), ("calls", old), ("work", old), ("changes", now - 90 * 86400),
            ("lines", raw), ("spans", raw))])

    # ------------------------------------------------------------------ reading

    def services(self) -> list[str]:
        rows = self._read("SELECT service FROM series UNION SELECT service FROM work "
                          "UNION SELECT service FROM log_counts")
        return sorted(r[0] for r in rows if r[0])

    def metrics(self, service: str) -> list[str]:
        return sorted(m for s, m in self._series if s == service)

    def series(self, service: str, metric: str, start: float, end: float) -> tuple[list[float], list[float]]:
        sid = self._series.get((service, metric))
        rows = self._read("SELECT t, sum / n FROM points WHERE series = ? AND t >= ? AND t < ? ORDER BY t",
                          (sid, start, end)) if sid else []
        return [float(t) for t, _ in rows], [v for _, v in rows]

    def heard(self, start: float, end: float) -> dict[str, tuple[int, float, float]]:
        """service -> (minutes with any metric in them, the first, the last)."""
        rows = self._read("SELECT s.service, COUNT(DISTINCT p.t), MIN(p.t), MAX(p.t) FROM series s CROSS JOIN points p "
                          "ON p.series = s.id AND p.t >= ? AND p.t < ? GROUP BY s.service", (start, end))
        return {service: (n, float(first), float(last)) for service, n, first, last in rows}

    def log_counts(self, start: float, onset: float, end: float, service: str | None = None,
                   guard: float = 0.0) -> tuple[dict, dict[int, Pattern], float]:
        """((service, pattern) -> (before, since, first seen since), patterns, minutes of logs there
        are before the onset). The last `guard` seconds before the onset count as neither."""
        where, args = ("AND service = ?", (service,)) if service else ("", ())
        rows = self._read(
            f"SELECT service, pattern, SUM(n * (t < ?)), SUM(n * (t >= ?)), MIN(CASE WHEN t >= ? THEN t END) "
            f"FROM log_counts WHERE t >= ? AND t < ? AND NOT (t >= ? AND t < ?) {where} GROUP BY service, pattern",
            (onset, onset, onset, start, end, onset - guard, onset, *args))
        first = self._read("SELECT MIN(t) FROM log_counts WHERE t >= ?", (start,))[0][0]
        minutes = max((onset - guard - (first if first is not None else onset)) / 60, 1.0)
        return ({(s, p): (b, a, float(f or 0)) for s, p, b, a, f in rows}, self._miner.patterns, minutes)

    def search_logs(self, start: float, end: float, service: str | None = None, text: str = "",
                    level: str | None = None, trace_id: str = "", limit: int = 50) -> list[LogLine]:
        where, args = ["t >= ?", "t < ?"], [start, end]
        for clause, value in (("service = ?", service), ("level = ?", level), ("trace = ?", trace_id)):
            if value:
                where.append(clause)
                args.append(value)
        for word in text.split()[:8]:
            where.append("message LIKE ? ESCAPE '\\'")
            args.append("%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
        rows = self._read(f"SELECT t, service, level, message, trace FROM lines WHERE {' AND '.join(where)} "
                          f"ORDER BY t LIMIT ?", (*args, max(1, min(limit, 500))))
        return [LogLine(*r) for r in rows]

    def _stats(self, where: str, args: tuple) -> TraceStats:
        out = TraceStats()
        for caller, callee, calls, errors, total, wire in self._read(
                f"SELECT caller, callee, calls, errors, total, wire FROM calls WHERE {where}", args):
            c = out._call(caller, callee)
            c.calls += calls
            c.errors += errors
            c.total.merge(_unpack(total))
            c.wire.merge(_unpack(wire))
        for service, requests, errors, own in self._read(
                f"SELECT service, requests, errors, own FROM work WHERE {where}", args):
            w = out._work(service)
            w.requests += requests
            w.errors += errors
            w.own.merge(_unpack(own))
        return out

    def trace_stats(self, start: float, end: float) -> TraceStats:
        return self._stats("t >= ? AND t < ?", (start, end))

    def dependencies(self, start: float, end: float, least: int = 3) -> dict[str, list[str]]:
        """Service -> what it calls, like `TraceStats.dependencies` but cheap over a whole day."""
        out: dict[str, list[str]] = {}
        for caller, callee in self._read("SELECT caller, callee FROM calls WHERE t >= ? AND t < ? GROUP BY caller, callee "
                                         "HAVING SUM(calls) >= ? ORDER BY caller, callee", (start, end, least)):
            out.setdefault(caller, []).append(callee)
        return out

    def find_traces(self, start: float, end: float, service: str | None = None, errors_only: bool = False,
                    limit: int = 5) -> list[list[Span]]:
        """Whole traces: failed ones first, then the slowest."""
        where, args = "t >= ? AND t < ?", [start, end]
        if service:
            where, args = where + " AND service = ?", [*args, service]
        if errors_only:
            where += " AND error = 1"
        ids = self._read(f"SELECT trace FROM spans WHERE {where} GROUP BY trace "
                         f"ORDER BY MAX(error) DESC, MAX(ms) DESC LIMIT ?", (*args, max(1, min(limit, 20))))
        out = []
        for (trace,) in ids:
            rows = self._read("SELECT trace, span, parent, service, operation, t, ms, error, peer FROM spans "
                              "WHERE trace = ? ORDER BY t", (trace,))
            out.append([Span(*r[:7], bool(r[7]), r[8]) for r in rows])
        return out

    def changes(self, start: float, end: float, service: str | None = None) -> list[ChangeEvent]:
        """Newest first. Asking about one service also returns changes that name none."""
        where, args = ("AND service IN (?, '')", (service,)) if service else ("", ())
        rows = self._read(f"SELECT body FROM changes WHERE t >= ? AND t < ? {where} ORDER BY t DESC",
                          (start, end, *args))
        out = []
        for (body,) in rows:
            d = json.loads(body)
            out.append(ChangeEvent(**{**d, "at": parse_ts(d["at"])}))
        return out

    # ------------------------------------------------------------------ derived

    def derived_metrics(self, start: float, end: float) -> list[tuple[str, str, datetime, float]]:
        """Request rate, error rate and latency from traces, and error lines from logs, as ordinary
        metric samples: a service that only sends traces is watched like any other."""
        out = []
        for t, service, requests, errors, own in self._read(
                "SELECT t, service, requests, errors, own FROM work WHERE t >= ? AND t < ?", (start, end)):
            when = datetime.fromtimestamp(t, tz=timezone.utc)
            out.append((service, "trace_rps", when, requests / MINUTE))
            if requests >= 10:
                out.append((service, "trace_error_rate", when, min(1.0, errors / requests)))
                out.append((service, "trace_own_latency_p90_ms", when, _unpack(own).quantile(0.9)))
        for t, service, n in self._read(
                "SELECT t, service, SUM(n * (level = 'error')) FROM log_counts JOIN patterns ON pattern = patterns.id "
                "WHERE t >= ? AND t < ? GROUP BY t, service", (start, end)):
            out.append((service, "log_errors_per_min", datetime.fromtimestamp(t, tz=timezone.utc), float(n)))
        out.sort(key=lambda s: s[2])
        return out
