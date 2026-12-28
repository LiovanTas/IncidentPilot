"""OpenTelemetry bodies, as SDKs and the Collector write them in JSON and in protobuf."""

from __future__ import annotations

import gzip
import random
import struct

import pytest

from incidentpilot import otlp

T = 1_790_000_040


def nano(seconds: float) -> str:
    return str(round(seconds * 1000) * 10 ** 6)


def attrs(**values):
    return [{"key": k.replace("__", "."), "value": {"intValue": str(v)} if isinstance(v, int) else {"stringValue": v}}
            for k, v in values.items()]


def body(outer, inner, leaf, records, service="cart"):
    return {outer: [{"resource": {"attributes": attrs(service__name=service)}, inner: [{leaf: records}]}]}


def test_spans_and_the_peer_of_a_call_to_something_silent():
    spans = otlp.read_spans(body("resourceSpans", "scopeSpans", "spans", [
        {"traceId": "t", "spanId": "a", "name": "GET /", "kind": 2, "startTimeUnixNano": nano(T),
         "endTimeUnixNano": nano(T + 0.25), "status": {"code": 2}},
        {"traceId": "t", "spanId": "b", "parentSpanId": "a", "name": "SELECT", "kind": "SPAN_KIND_CLIENT",
         "startTimeUnixNano": nano(T), "endTimeUnixNano": nano(T + 0.1), "attributes": attrs(db__system="mysql")}]))
    assert (spans[0].service, spans[0].duration_ms, spans[0].error, spans[0].peer) == ("cart", 250.0, True, "")
    assert (spans[1].parent_id, spans[1].peer, spans[1].error) == ("a", "mysql", False)


def test_logs_keep_level_trace_and_stack():
    rows = otlp.read_logs(body("resourceLogs", "scopeLogs", "logRecords", [
        {"timeUnixNano": nano(T), "severityNumber": 17, "body": {"stringValue": "boom"}, "traceId": "t9",
         "attributes": attrs(exception__stacktrace="Traceback ...")},
        {"observedTimeUnixNano": nano(T), "severityNumber": "SEVERITY_NUMBER_WARN2", "body": {"stringValue": "hm"}},
        {"timeUnixNano": nano(T), "body": {"stringValue": "  "}}]))
    assert rows == [("cart", float(T), "boom\nTraceback ...", "error", "t9"), ("cart", float(T), "hm", "warn", "")]


def metric(name, kind, points, **more):
    return body("resourceMetrics", "scopeMetrics", "metrics", [{"name": name, kind: {"dataPoints": points, **more}}])


def test_a_running_total_becomes_a_rate_and_a_restart_is_not_a_drop():
    read = otlp.MetricReader().read

    def total(seconds, value):
        return [(s, m, round(v, 3)) for s, m, _, v in read(metric("jobs", "sum", [
            {"timeUnixNano": nano(T + seconds), "asInt": str(value)}], isMonotonic=True, aggregationTemporality=2))]
    assert total(0, 100) == []
    assert total(60, 160) == [("cart", "jobs", 1.0)]
    assert total(120, 5) == []                      # the process restarted and began again
    assert total(180, 65) == [("cart", "jobs", 1.0)]


def test_gauges_are_averaged_over_instances():
    out = otlp.MetricReader().read(metric("heap", "gauge", [
        {"timeUnixNano": nano(T), "asDouble": 10}, {"timeUnixNano": nano(T + 5), "asDouble": 30}]))
    assert [(m, v) for _, m, _, v in out] == [("heap", 20.0)]


def test_server_durations_become_rate_latency_and_errors():
    def point(code, counts):
        return {"startTimeUnixNano": nano(T), "timeUnixNano": nano(T + 60), "bucketCounts": counts,
                "explicitBounds": [0.1, 0.2, 0.4], "attributes": attrs(http__response__status_code=code)}
    out = otlp.MetricReader().read(metric("http.server.request.duration", "histogram", [
        point(200, ["40", "40", "0", "0"]), point(503, ["0", "0", "20", "0"]), point(404, ["20", "0", "0", "0"])],
        aggregationTemporality=1))
    got = {m: v for _, m, _, v in out}
    assert got["rps"] == pytest.approx(2.0) and got["error_rate"] == pytest.approx(20 / 120)
    assert 200 <= got["latency_p90_ms"] <= 400


@pytest.mark.parametrize("read, payload", [
    (otlp.read_spans, {"resourceSpans": [{"scopeSpans": [{"spans": [{"name": "no ids"}]}]}]}),
    (otlp.read_spans, {"resourceSpans": "x"}), (otlp.read_logs, {"resourceLogs": [3]}),
    (otlp.MetricReader().read, {"resourceMetrics": [{"scopeMetrics": [{"metrics": [{}]}]}]})])
def test_what_is_not_otlp_is_refused_politely(read, payload):
    with pytest.raises(otlp.BadBody):
        read(payload)


# -------------------------------------------------------------------------- protobuf
#
# Written out by hand from the field numbers in opentelemetry-proto, and not from the reader's table.


def varint(n):
    out = b""
    while n > 127:
        out, n = out + bytes([n & 127 | 128]), n >> 7
    return out + bytes([n])


def sized(field, value):
    value = value.encode() if isinstance(value, str) else value
    return varint(field << 3 | 2) + varint(len(value)) + value


def number(field, n):
    return varint(field << 3) + varint(n % 2 ** 64)


def eight(field, kind, value):
    return varint(field << 3 | 1) + struct.pack("<" + kind, value)


def at(field, seconds):
    return eight(field, "Q", int(nano(seconds)))


def pair(key, value):
    return sized(1, key) + sized(2, number(3, value) if isinstance(value, int) else sized(1, value))


def request(leaf_field, *records, service="cart"):
    scope = sized(1, sized(1, "some.library") + sized(2, "1.0"))        # not something we read
    return sized(1, sized(1, sized(1, pair("service.name", service))) + sized(2, scope + b"".join(
        sized(leaf_field, r) for r in records)) + sized(3, "https://schema"))


TRACE, SPAN, PARENT = bytes(range(16)), b"\x0a" * 8, b"\x0b" * 8
SPANS = request(2, sized(1, TRACE) + sized(2, SPAN) + sized(3, "state") + sized(4, PARENT) + sized(5, "SELECT") + number(6, 3)
                + at(7, T) + at(8, T + 0.25) + sized(9, pair("db.system", "mysql")) + number(10, 4)
                + sized(11, at(1, T) + sized(2, "event")) + sized(15, sized(2, "why") + number(3, 2))
                + varint(16 << 3 | 5) + b"\1\0\0\0")
LOGS = request(2, at(1, T) + number(2, 17) + sized(3, "Error") + sized(5, sized(1, "boom é")) + sized(9, TRACE)
               + sized(6, pair("exception.stacktrace", "Traceback ...")))


def histogram(code, counts, packed=True):
    counts = sized(6, struct.pack(f"<{len(counts)}Q", *counts)) if packed else b"".join(eight(6, "Q", c) for c in counts)
    return (at(2, T) + at(3, T + 60) + eight(4, "Q", 80) + eight(5, "d", 9.5) + counts
            + sized(7, struct.pack("<3d", 0.1, 0.2, 0.4)) + sized(9, pair("http.response.status_code", code)))


METRICS = request(2, sized(1, "http.server.request.duration") + sized(3, "s") + sized(9, sized(1, histogram(200, [40, 40, 0, 0]))
                  + sized(1, histogram(503, [0, 0, 20, 0], packed=False)) + number(2, 1)),
                  sized(1, "heap") + sized(5, sized(1, at(3, T) + eight(4, "d", 10.0)) + sized(1, at(3, T) + eight(6, "q", -30))))


def test_protobuf_spans_logs_and_metrics():
    [span] = otlp.read_spans(otlp.from_protobuf(SPANS, "traces"))
    assert (span.service, span.operation, span.trace_id, span.span_id, span.parent_id) == (
        "cart", "SELECT", TRACE.hex(), SPAN.hex(), PARENT.hex())
    assert (span.start, span.duration_ms, span.error, span.peer) == (T, 250.0, True, "mysql")

    assert otlp.read_logs(otlp.from_protobuf(LOGS, "logs")) == [
        ("cart", float(T), "boom é\nTraceback ...", "error", TRACE.hex())]

    got = {m: v for _, m, _, v in otlp.MetricReader().read(otlp.from_protobuf(METRICS, "metrics"))}
    assert got["rps"] == pytest.approx(100 / 60) and got["error_rate"] == 0.2 and got["heap"] == -10.0


def test_protobuf_running_totals():
    read = otlp.MetricReader().read

    def total(seconds, value):
        point = sized(1, at(3, T + seconds) + eight(6, "q", value))
        return [v for *_, v in read(otlp.from_protobuf(request(2, sized(1, "jobs") + sized(7, point + number(2, 2) + number(3, 1))), "metrics"))]
    assert total(0, 100) == [] and total(60, 160) == [1.0]


def test_broken_protobuf_is_refused_and_never_crashes():
    deep = sized(1, "x")
    for _ in range(200):
        deep = sized(5, sized(1, deep))
    with pytest.raises(otlp.BadBody, match="deeply"):
        otlp.from_protobuf(request(2, sized(5, deep)), "logs")

    rng = random.Random(4)
    refused = 0
    for signal, whole, read in (("traces", SPANS, otlp.read_spans), ("logs", LOGS, otlp.read_logs),
                                ("metrics", METRICS, otlp.MetricReader().read)):
        for _ in range(3000):
            body = bytearray(whole[:rng.randrange(1, len(whole))] if rng.random() < 0.3 else whole)
            for _ in range(rng.randrange(1, 4)):
                body[rng.randrange(len(body))] = rng.randrange(256)
            try:
                read(otlp.from_protobuf(bytes(body), signal))
            except otlp.BadBody:
                refused += 1
    assert refused > 1000


def test_gzip_is_undone_but_a_bomb_is_not(monkeypatch):
    assert otlp.unpack(gzip.compress(b"{}"), "gzip") == b"{}" and otlp.unpack(b"{}") == b"{}"
    monkeypatch.setattr(otlp, "MAX_BODY", 1000)
    for bad, encoding in ((gzip.compress(b"0" * 100_000), "gzip"), (b"not gzip", "gzip"), (b"{}", "br")):
        with pytest.raises(otlp.BadBody):
            otlp.unpack(bad, encoding)
