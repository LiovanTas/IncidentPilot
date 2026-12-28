"""Error-budget burn alerts.

A 99.9% objective allows 43 minutes of failure in 30 days. What matters is not whether errors are
"high" but how fast that allowance is going. Following the multi-window method in Google's Site
Reliability Workbook (ch. 5): alert when the budget burns fast over a long window, so it matters,
and over a short one too, so it is still happening.

Objectives come from the service map: `"slo": {"availability_target": 0.999}` for everything, and
the same key on a service to override it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from .models import Alert
from .store import Telemetry

HOUR = 3600.0


@dataclass(frozen=True)
class Rule:
    long_h: float
    short_h: float
    burn: float                 # times faster than the budget allows
    severity: str


# At these speeds a 30-day budget loses 2% in an hour, 5% in six hours, 10% in three days.
RULES = (Rule(1, 5 / 60, 14.4, "sev1"), Rule(6, 0.5, 6.0, "sev2"), Rule(72, 6, 1.0, "sev3"))

ERROR_METRICS = ("error_rate", "trace_error_rate")
TRAFFIC_METRICS = ("rps", "trace_rps")
MIN_REQUESTS = 100              # in the long window; below it one failure is a large percentage


@dataclass
class Burn:
    service: str
    target: float
    rule: Rule
    long_rate: float            # failure share over the long window
    burn: float                 # over the long window

    @property
    def hours_to_empty(self) -> float:
        return 30 * 24 / self.burn if self.burn > 0 else float("inf")


def target_for(service: str, topology: dict) -> float:
    default = topology.get("slo", {}).get("availability_target", 0.999)
    own = topology.get("services", {}).get(service, {}).get("slo", {})
    return min(max(float(own.get("availability_target", default)), 0.0), 0.99999)


def failure_share(store: Telemetry, service: str, start: float, end: float) -> tuple[float, float] | None:
    """(share of requests that failed, requests). Weighted by traffic, so a bad minute at 4am does
    not count like one at noon. None when there is no error metric to go by."""
    have = set(store.metrics(service))
    errors = next((m for m in ERROR_METRICS if m in have), None)
    if errors is None:
        return None
    times, rates = store.series(service, errors, start, end)
    if not times:
        return None
    traffic = next((m for m in TRAFFIC_METRICS if m in have), None)
    weights = dict(zip(*store.series(service, traffic, start, end))) if traffic else {}
    total = failed = 0.0
    for t, rate in zip(times, rates):
        requests = 60.0 * weights.get(t, 0.0) if weights else 60.0
        total += requests
        failed += requests * min(max(rate, 0.0), 1.0)
    return (failed / total if total else 0.0), total


def burning(store: Telemetry, topology: dict, now: float, services: list[str] | None = None) -> list[Burn]:
    """The most urgent rule each service currently breaks."""
    out = []
    for service in services if services is not None else store.services():
        allowed = 1.0 - target_for(service, topology)
        for rule in RULES:
            long = failure_share(store, service, now - rule.long_h * HOUR, now)
            if long is None or long[1] < MIN_REQUESTS or long[0] / allowed < rule.burn:
                continue
            # A window with little data in it would let a five-minute blip stand in for three days.
            times, _ = store.series(service, _error_metric(store, service), now - rule.long_h * HOUR, now)
            if now - times[0] < 0.5 * rule.long_h * HOUR:
                continue
            short = failure_share(store, service, now - rule.short_h * HOUR, now)
            if short is None or short[0] / allowed < rule.burn:
                continue
            out.append(Burn(service, 1.0 - allowed, rule, long[0], long[0] / allowed))
            break
    return out


def _error_metric(store: Telemetry, service: str) -> str:
    have = set(store.metrics(service))
    return next(m for m in ERROR_METRICS if m in have)


def budget_left(store: Telemetry, service: str, topology: dict, now: float, days: float = 30.0) -> dict | None:
    """How much of the budget remains, and how many days of data that is based on."""
    found = failure_share(store, service, now - days * 86400, now)
    if found is None:
        return None
    times, _ = store.series(service, _error_metric(store, service), now - days * 86400, now)
    covered = (now - times[0]) / 86400
    allowed = 1.0 - target_for(service, topology)
    # Failures so far against what a full window allows, at the traffic seen so far.
    spent = found[0] / allowed * min(covered / days, 1.0)
    return {"service": service, "target": round(1.0 - allowed, 6), "failure_share": round(found[0], 6),
            "budget_left_pct": round(max(0.0, 1.0 - spent) * 100, 1), "days_of_data": round(covered, 1),
            "window_days": days}


def to_alert(burn: Burn, now: float) -> Alert:
    rule = burn.rule
    window = f"{rule.long_h:g} h"
    left = burn.hours_to_empty
    empties = f"{left:.0f} hours" if left < 72 else f"{left / 24:.0f} days"
    return Alert(
        fingerprint=f"slo-{burn.service}", source="incidentpilot-slo", service=burn.service,
        severity=rule.severity,
        title=f"{burn.service} is spending its error budget {burn.burn:.1f}x too fast",
        description=f"{burn.long_rate:.2%} of requests failed over the last {window}, against an objective of "
                    f"{burn.target:.3%}. At this rate a full 30-day budget lasts {empties}.",
        started_at=datetime.fromtimestamp(now, tz=timezone.utc), labels={"detected_by": "incidentpilot"},
        metrics={"error_rate_after": burn.long_rate, "error_budget_burn_rate": round(burn.burn, 2),
                 "onset_range_minutes": rule.long_h * 60},
    )
