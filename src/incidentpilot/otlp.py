"""OpenTelemetry in, over OTLP/HTTP.

Traces, logs and metrics in the standard format, so a service that already exports OpenTelemetry
only needs a second exporter. Protobuf bodies are turned into the shape of the JSON ones first
(`otlp_protobuf.py`), and everything here reads that shape.

Counters and histograms usually arrive as running totals, so the reader remembers the last value of
each stream and reports what happened in between.
"""

from __future__ import annotations

import math
import threading
import zlib
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Iterator

from . import otlp_protobuf
from .traces import Span

Sample = tuple[str, str, datetime, float]
LogRow = tuple[str, float, str, "str | None", str]          # service, time, text, level, trace

MAX_BODY = 32 * 1024 * 1024
MAX_STREAMS = 100_000           # counters remembered at once
CUMULATIVE = (2, "AGGREGATION_TEMPORALITY_CUMULATIVE")

# Request durations, whose status codes also say how many requests failed.
_SERVER = {"http.server.request.duration": 1000.0, "http.server.duration": 1.0,
           "rpc.server.duration": 1.0, "rpc.server.call.duration": 1000.0}


class BadBody(ValueError):
    """The body cannot be read. The message is safe to return."""


def unpack(body: bytes, encoding: str = "") -> bytes:
    """Undo gzip, refusing to inflate past the limit however small the compressed body was."""
    if encoding.lower() not in ("gzip", "x-gzip"):
        if encoding and encoding.lower() != "identity":
            raise BadBody(f"unsupported Content-Encoding {encoding!r}; use gzip")
        return body
    inflater = zlib.decompressobj(wbits=31)
    try:
        out = inflater.decompress(body, MAX_BODY + 1)
    except zlib.error as exc:
        raise BadBody("the body is not valid gzip") from exc
    if len(out) > MAX_BODY:
        raise BadBody("the body is too large once decompressed")
    return out


def from_protobuf(body: bytes, signal: str) -> dict[str, Any]:
    try:
        return otlp_protobuf.decode(body, signal)
    except ValueError as exc:
        raise BadBody(f"not OTLP {signal} in protobuf ({exc})") from exc


# ------------------------------------------------------------------------ the format


def _value(v: Any) -> Any:
    if not isinstance(v, dict):
        return v
    if "arrayValue" in v:
        return [_value(x) for x in v["arrayValue"].get("values", [])]
    if "kvlistValue" in v:
        return _attributes(v["kvlistValue"].get("values"))
    return next(iter(v.values()), "")


def _attributes(rows: Any) -> dict[str, Any]:
    return {str(r["key"]): _value(r.get("value")) for r in rows or [] if isinstance(r, dict) and "key" in r}


def _nanos(value: Any) -> float:
    return int(value or 0) / 1e9


def _groups(payload: dict, outer: str, inner: str, leaf: str) -> Iterator[tuple[str, dict, dict]]:
    """(service, resource attributes, record) for each record in any of the three signals."""
    for resource in payload.get(outer) or []:
        attributes = _attributes((resource.get("resource") or {}).get("attributes"))
        service = str(attributes.get("service.name") or attributes.get("k8s.deployment.name") or "unknown")
        for scope in resource.get(inner) or []:
            for record in scope.get(leaf) or []:
                yield service, attributes, record


def _guard(what: str):
    """Turn any surprise in the shape of a body into a message for whoever sent it."""
    def wrap(read):
        def inner(*args, **kwargs):
            try:
                return read(*args, **kwargs)
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError) as exc:
                raise BadBody(f"not OTLP {what} ({type(exc).__name__}: {exc})") from exc
        return inner
    return wrap


# --------------------------------------------------------------------------- traces


@_guard("traces")
def read_spans(payload: dict) -> list[Span]:
    out = []
    for service, _, s in _groups(payload, "resourceSpans", "scopeSpans", "spans"):
        a = _attributes(s.get("attributes"))
        start = _nanos(s.get("startTimeUnixNano"))
        calling = s.get("kind") in (3, "SPAN_KIND_CLIENT", 4, "SPAN_KIND_PRODUCER")
        # Databases and queues send no spans of their own, so the caller's attributes name them.
        peer = a.get("peer.service") or a.get("service.peer.name") or a.get("db.system.name") \
            or a.get("db.system") or a.get("messaging.system") or ""
        out.append(Span(
            trace_id=str(s["traceId"]), span_id=str(s["spanId"]), parent_id=str(s.get("parentSpanId") or ""),
            service=service, operation=str(s.get("name", "")), start=start,
            # Subtracted before dividing: an epoch in nanoseconds does not fit in a float.
            duration_ms=max(0, int(s.get("endTimeUnixNano") or 0) - int(s.get("startTimeUnixNano") or 0)) / 1e6,
            error=(s.get("status") or {}).get("code") in (2, "STATUS_CODE_ERROR"),
            peer=str(peer) if calling else ""))
    return out


# ----------------------------------------------------------------------------- logs


def _level(record: dict) -> str | None:
    n = record.get("severityNumber")
    if isinstance(n, str) and not n.isdigit():
        n = {"TRACE": 1, "DEBUG": 5, "INFO": 9, "WARN": 13, "ERROR": 17, "FATAL": 21}.get(
            n.removeprefix("SEVERITY_NUMBER_").rstrip("234"), 0)
    n = int(n or 0)
    if n:
        return "error" if n >= 17 else "warn" if n >= 13 else "info" if n >= 9 else "debug"
    return str(record["severityText"]).lower() if record.get("severityText") else None


@_guard("logs")
def read_logs(payload: dict) -> list[LogRow]:
    out = []
    for service, _, r in _groups(payload, "resourceLogs", "scopeLogs", "logRecords"):
        body = _value(r.get("body"))
        text = body if isinstance(body, str) else str(body or "")
        a = _attributes(r.get("attributes"))
        if a.get("exception.stacktrace"):
            text += "\n" + str(a["exception.stacktrace"])
        elif a.get("exception.type") or a.get("exception.message"):
            text += f"\n{a.get('exception.type', 'Exception')}: {a.get('exception.message', '')}"
        if text.strip():
            out.append((service, _nanos(r.get("timeUnixNano") or r.get("observedTimeUnixNano")), text,
                        _level(r), str(r.get("traceId") or "")))
    return out


# -------------------------------------------------------------------------- metrics


class MetricReader:
    """Turns OTLP metrics into one number per service, metric and minute."""

    def __init__(self) -> None:
        self._last: OrderedDict[tuple, tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def _since_last(self, key: tuple, at: float, total: Any) -> tuple[float, Any] | None:
        """(seconds since the previous total, that total), or None for the first or after a restart."""
        before = self._last.pop(key, None)
        self._last[key] = (at, total)
        if len(self._last) > MAX_STREAMS:
            self._last.popitem(last=False)
        if before is None or at <= before[0]:
            return None
        counts = zip(total, before[1]) if isinstance(total, tuple) else ((total, before[1]),)
        return (at - before[0], before[1]) if all(n >= o for n, o in counts) else None

    @_guard("metrics")
    def read(self, payload: dict) -> list[Sample]:
        level: dict[tuple[str, str, int], list[float]] = {}         # averaged
        flow: dict[tuple[str, str, int], float] = {}                # added up
        spread: dict[tuple[str, str, int], dict] = {}               # histograms, merged

        with self._lock:
            for service, resource, m in _groups(payload, "resourceMetrics", "scopeMetrics", "metrics"):
                name = str(m["name"])
                where = (service, str(resource.get("service.instance.id") or resource.get("k8s.pod.name")
                                      or resource.get("host.name") or ""), name)
                kind = next((k for k in ("gauge", "sum", "histogram") if k in m), None)
                if kind is None:
                    continue                # exponential histograms and summaries are not read
                data = m[kind]
                cumulative = data.get("aggregationTemporality") in CUMULATIVE
                for p in data.get("dataPoints") or []:
                    at = _nanos(p.get("timeUnixNano"))
                    slot = (service, name, int(at) // 60 * 60)
                    a = _attributes(p.get("attributes"))
                    stream = (*where, *sorted((k, str(v)) for k, v in a.items()))
                    if kind == "histogram":
                        self._histogram(p, a, at, slot, stream, cumulative, spread)
                        continue
                    value = float(p.get("asDouble", p.get("asInt", 0)))
                    if not math.isfinite(value):
                        continue
                    if kind == "gauge" or not data.get("isMonotonic"):
                        level.setdefault(slot, []).append(value)
                    elif cumulative:
                        step = self._since_last(stream, at, value)
                        if step:
                            flow[slot] = flow.get(slot, 0.0) + (value - step[1]) / step[0]
                    else:
                        seconds = at - _nanos(p.get("startTimeUnixNano"))
                        if 0 < seconds < 86400:
                            flow[slot] = flow.get(slot, 0.0) + value / seconds

        out = [(s, n, _when(t), sum(v) / len(v)) for (s, n, t), v in level.items()]
        out += [(s, n, _when(t), v) for (s, n, t), v in flow.items()]
        for (service, name, t), h in spread.items():
            out += _summarise(service, name, t, h)
        return sorted(out, key=lambda s: s[2])

    def _histogram(self, p: dict, a: dict, at: float, slot: tuple, stream: tuple, cumulative: bool,
                   spread: dict) -> None:
        counts = tuple(int(c) for c in p.get("bucketCounts") or [])
        bounds = tuple(float(b) for b in p.get("explicitBounds") or [])
        if len(counts) != len(bounds) + 1:
            return
        seconds = at - _nanos(p.get("startTimeUnixNano"))
        if cumulative:
            step = self._since_last(stream, at, counts)
            if step is None:
                return
            seconds, before = step
            counts = tuple(n - o for n, o in zip(counts, before)) if len(before) == len(counts) else counts
        h = spread.setdefault(slot, {"bounds": bounds, "counts": [0] * len(counts), "failed": 0, "seconds": 0.0})
        if h["bounds"] != bounds:
            return
        h["counts"] = [x + y for x, y in zip(h["counts"], counts)]
        h["seconds"] = max(h["seconds"], seconds if 0 < seconds < 86400 else 0.0)
        code = str(a.get("http.response.status_code") or a.get("http.status_code") or "")
        grpc = a.get("rpc.grpc.status_code")
        # Only what went wrong on the server's side; a 404 is somebody else's mistake.
        if code.startswith("5") or a.get("error.type") and not code.startswith("4") \
                or str(grpc) in ("2", "4", "8", "13", "14", "15"):
            h["failed"] += sum(counts)


def _summarise(service: str, name: str, t: int, h: dict) -> list[Sample]:
    total = sum(h["counts"])
    if not total:
        return []
    p90, when = _quantile(h["bounds"], h["counts"], 0.9), _when(t)
    if name not in _SERVER:
        return [(service, f"{name}.p90", when, p90)]
    out = [(service, "latency_p90_ms", when, p90 * _SERVER[name])]
    if h["seconds"]:
        out.append((service, "rps", when, total / h["seconds"]))
    if total >= 10:
        out.append((service, "error_rate", when, h["failed"] / total))
    return out


def _quantile(bounds: tuple[float, ...], counts: list[int], q: float) -> float:
    """Read between the edges of the bucket the quantile falls in."""
    want, run = q * sum(counts), 0
    for i, n in enumerate(counts):
        if n and run + n >= want:
            low = bounds[i - 1] if i else 0.0
            high = bounds[i] if i < len(bounds) else low        # the last bucket has no upper edge
            return low + (high - low) * (want - run) / n
        run += n
    return bounds[-1] if bounds else 0.0


def _when(t: int) -> datetime:
    return datetime.fromtimestamp(t, tz=timezone.utc)
