"""How IncidentPilot itself is doing, in the text format Prometheus scrapes.

A tool that watches production has to be watched too: whether telemetry is arriving, how long a
diagnosis takes, what the model costs, and how often responders say it was right.
"""

from __future__ import annotations

import threading
from bisect import bisect_left

HELP = {
    "incidentpilot_samples_total": "Metric samples received.",
    "incidentpilot_log_lines_total": "Log lines received.",
    "incidentpilot_spans_total": "Spans received.",
    "incidentpilot_changes_total": "Change events received, by kind.",
    "incidentpilot_alerts_total": "Alerts filed, by what happened to them.",
    "incidentpilot_rejected_total": "Requests refused, by reason.",
    "incidentpilot_diagnoses_total": "Diagnoses finished, by source and cause.",
    "incidentpilot_diagnosis_failures_total": "Diagnoses that raised an error.",
    "incidentpilot_diagnosis_seconds": "Time from starting a diagnosis to its verdict.",
    "incidentpilot_model_tokens_total": "Tokens used, by type.",
    "incidentpilot_feedback_total": "What responders said about verdicts.",
    "incidentpilot_notifications_total": "Messages sent, by channel and result.",
    "incidentpilot_watch_failures_total": "Watch cycles that raised an error.",
    "incidentpilot_open_incidents": "Incidents open now.",
    "incidentpilot_series_watched": "Metric series being watched.",
    "incidentpilot_last_cycle_timestamp_seconds": "When the watch loop last finished.",
}
_SECONDS = (1, 5, 15, 30, 60, 120, 300, 600)


class SelfMetrics:
    def __init__(self) -> None:
        self._values: dict[tuple[str, tuple], float] = {}
        self._times: dict[str, list[float]] = {}        # per bucket, then the sum
        self._lock = threading.Lock()

    def add(self, name: str, amount: float = 1, **labels: str) -> None:
        key = (name, tuple(sorted(labels.items())))
        with self._lock:
            self._values[key] = self._values.get(key, 0) + amount

    def set(self, name: str, value: float) -> None:
        with self._lock:
            self._values[name, ()] = value

    def time(self, name: str, seconds: float) -> None:
        with self._lock:
            row = self._times.setdefault(name, [0.0] * (len(_SECONDS) + 2))
            row[bisect_left(_SECONDS, seconds)] += 1
            row[-1] += seconds

    def get(self, name: str, **labels: str) -> float:
        return self._values.get((name, tuple(sorted(labels.items()))), 0)

    def render(self) -> str:
        with self._lock:
            values, times = sorted(self._values.items()), {k: list(v) for k, v in self._times.items()}
        lines, last = [], ""
        for (name, labels), value in values:
            if name != last:
                lines += [f"# HELP {name} {HELP.get(name, name)}",
                          f"# TYPE {name} {'counter' if name.endswith('_total') else 'gauge'}"]
                last = name
            shown = ",".join(f'{k}="{_escape(v)}"' for k, v in labels)
            lines.append(f"{name}{'{' + shown + '}' if shown else ''} {value:.15g}")
        for name, row in sorted(times.items()):
            lines += [f"# HELP {name} {HELP.get(name, name)}", f"# TYPE {name} histogram"]
            run = 0.0
            for edge, n in zip((*_SECONDS, "+Inf"), row):
                run += n
                lines.append(f'{name}_bucket{{le="{edge}"}} {run:g}')
            lines += [f"{name}_sum {row[-1]:.15g}", f"{name}_count {run:g}"]
        return "\n".join(lines) + "\n"


def _escape(value: object) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


metrics = SelfMetrics()
