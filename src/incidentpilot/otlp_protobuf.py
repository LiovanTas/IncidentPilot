"""OTLP's protobuf encoding, read without a compiled schema.

Most OpenTelemetry SDKs send protobuf unless told otherwise, and some can send nothing else. Only
the fields `otlp.py` uses are named here; anything else is skipped, which is how protobuf is meant
to be read. The result has the shape of OTLP's JSON, so both encodings share everything after this.

Field numbers are from github.com/open-telemetry/opentelemetry-proto (common, trace, logs, metrics v1).
"""

from __future__ import annotations

import struct
from typing import Any

MAX_DEPTH = 32                  # an attribute may hold lists of lists; nothing real goes this deep

_VARINT, _EIGHT, _SIZED, _FOUR = 0, 1, 2, 5
_WIRE = {"int": _VARINT, "bool": _VARINT, "fixed64": _EIGHT, "sfixed64": _EIGHT, "double": _EIGHT}
_FORMAT = {"fixed64": "<Q", "sfixed64": "<q", "double": "<d"}
_unpack = {name: struct.Struct(f).unpack_from for name, f in _FORMAT.items()}

# message -> field number -> (name in OTLP's JSON, type, repeated)
_FIELDS: dict[str, dict[int, tuple[str, str, bool]]] = {
    "AnyValue": {1: ("stringValue", "str", False), 2: ("boolValue", "bool", False), 3: ("intValue", "int", False),
                 4: ("doubleValue", "double", False), 5: ("arrayValue", "ArrayValue", False),
                 6: ("kvlistValue", "KeyValueList", False), 7: ("bytesValue", "hex", False)},
    "ArrayValue": {1: ("values", "AnyValue", True)},
    "KeyValueList": {1: ("values", "KeyValue", True)},
    "KeyValue": {1: ("key", "str", False), 2: ("value", "AnyValue", False)},
    "Resource": {1: ("attributes", "KeyValue", True)},

    "traces": {1: ("resourceSpans", "ResourceSpans", True)},
    "ResourceSpans": {1: ("resource", "Resource", False), 2: ("scopeSpans", "ScopeSpans", True)},
    "ScopeSpans": {2: ("spans", "Span", True)},
    "Span": {1: ("traceId", "hex", False), 2: ("spanId", "hex", False), 4: ("parentSpanId", "hex", False),
             5: ("name", "str", False), 6: ("kind", "int", False), 7: ("startTimeUnixNano", "fixed64", False),
             8: ("endTimeUnixNano", "fixed64", False), 9: ("attributes", "KeyValue", True),
             15: ("status", "Status", False)},
    "Status": {3: ("code", "int", False)},

    "logs": {1: ("resourceLogs", "ResourceLogs", True)},
    "ResourceLogs": {1: ("resource", "Resource", False), 2: ("scopeLogs", "ScopeLogs", True)},
    "ScopeLogs": {2: ("logRecords", "LogRecord", True)},
    "LogRecord": {1: ("timeUnixNano", "fixed64", False), 2: ("severityNumber", "int", False),
                  3: ("severityText", "str", False), 5: ("body", "AnyValue", False),
                  6: ("attributes", "KeyValue", True), 9: ("traceId", "hex", False),
                  11: ("observedTimeUnixNano", "fixed64", False)},

    "metrics": {1: ("resourceMetrics", "ResourceMetrics", True)},
    "ResourceMetrics": {1: ("resource", "Resource", False), 2: ("scopeMetrics", "ScopeMetrics", True)},
    "ScopeMetrics": {2: ("metrics", "Metric", True)},
    "Metric": {1: ("name", "str", False), 5: ("gauge", "Gauge", False), 7: ("sum", "Sum", False),
               9: ("histogram", "Histogram", False)},
    "Gauge": {1: ("dataPoints", "NumberDataPoint", True)},
    "Sum": {1: ("dataPoints", "NumberDataPoint", True), 2: ("aggregationTemporality", "int", False),
            3: ("isMonotonic", "bool", False)},
    "Histogram": {1: ("dataPoints", "HistogramDataPoint", True), 2: ("aggregationTemporality", "int", False)},
    "NumberDataPoint": {2: ("startTimeUnixNano", "fixed64", False), 3: ("timeUnixNano", "fixed64", False),
                        4: ("asDouble", "double", False), 6: ("asInt", "sfixed64", False),
                        7: ("attributes", "KeyValue", True)},
    "HistogramDataPoint": {2: ("startTimeUnixNano", "fixed64", False), 3: ("timeUnixNano", "fixed64", False),
                           6: ("bucketCounts", "fixed64", True), 7: ("explicitBounds", "double", True),
                           9: ("attributes", "KeyValue", True)},
}


def decode(body: bytes, signal: str) -> dict[str, Any]:
    """An export request ("traces", "logs" or "metrics"). Raises ValueError if it is not one."""
    return _message(body, 0, len(body), signal, 0)


def status(message: str) -> bytes:
    """A google.rpc.Status, which is what a protobuf client expects to be told an error with."""
    text = message.encode()[:1000]
    return b"\x12" + _as_varint(len(text)) + text


def _as_varint(n: int) -> bytes:
    out = bytearray()
    while n > 0x7F:
        out.append(n & 0x7F | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def _varint(buf: bytes, at: int, end: int) -> tuple[int, int]:
    value = shift = 0
    while at < end and shift < 70:
        byte = buf[at]
        at += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value & 0xFFFFFFFFFFFFFFFF, at
        shift += 7
    raise ValueError("cut short, or not protobuf")


def _message(buf: bytes, at: int, end: int, name: str, depth: int) -> dict[str, Any]:
    if depth > MAX_DEPTH:
        raise ValueError("nested too deeply")
    fields, out = _FIELDS[name], {}
    while at < end:
        key, at = _varint(buf, at, end)
        wire = key & 7
        if wire == _VARINT:
            number, stop = _varint(buf, at, end)
        elif wire == _SIZED:
            size, at = _varint(buf, at, end)
            stop = at + size
        elif wire in (_EIGHT, _FOUR):
            stop = at + (8 if wire == _EIGHT else 4)
        else:
            raise ValueError(f"unknown wire type {wire}")
        if stop > end or key < 8:
            raise ValueError("cut short, or not protobuf")
        known = fields.get(key >> 3)
        if known:
            label, kind, many = known
            expected = _WIRE.get(kind, _SIZED)
            if wire == _SIZED and many and expected == _EIGHT:
                if (stop - at) % 8:
                    raise ValueError(f"{label} has a broken length")
                out.setdefault(label, []).extend(_unpack[kind](buf, i)[0] for i in range(at, stop, 8))
            elif wire != expected:
                raise ValueError(f"{label} has the wrong type")
            else:
                if kind == "int":
                    value: Any = number - (1 << 64) if number >> 63 else number
                elif kind == "bool":
                    value = bool(number)
                elif kind == "str":
                    value = buf[at:stop].decode("utf-8", "replace")
                elif kind == "hex":
                    value = buf[at:stop].hex()
                elif kind in _unpack:
                    value = _unpack[kind](buf, at)[0]
                else:
                    value = _message(buf, at, stop, kind, depth + 1)
                if many:
                    out.setdefault(label, []).append(value)
                else:
                    out[label] = value
        at = stop
    return out
