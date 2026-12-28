"""PagerDuty, through its Events API v2.

Used only for incidents this program found by itself. An alert that came from Alertmanager or
Datadog has already paged somebody there, and a second page for it teaches people to ignore both.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from .incidents import Incident
from .models import parse_ts, utcnow
from .selfmetrics import metrics

log = logging.getLogger("incidentpilot.paging")

URL = "https://events.pagerduty.com/v2/enqueue"
_SEVERITY = {"sev1": "critical", "sev2": "error", "sev3": "warning"}


def event(key: str, action: str, incident: Incident) -> dict[str, Any]:
    """The request body. `action` is trigger, acknowledge or resolve; the incident id ties them."""
    body: dict[str, Any] = {"routing_key": key, "event_action": action, "dedup_key": incident.id}
    if action == "trigger":
        verdict = incident.verdict or {}
        body["payload"] = {
            "summary": f"{incident.id} {incident.service}: {incident.title}"[:1024],
            "source": incident.service, "component": incident.service,
            "severity": _SEVERITY.get(incident.severity, "error"),
            "timestamp": parse_ts(incident.started_at).isoformat(),
            "custom_details": {k: v for k, v in {
                "affected": ", ".join(incident.services), "suspected cause": verdict.get("root_cause"),
                "confidence": f"{verdict['confidence']:.0%}" if verdict else None,
                "first step": (verdict.get("remediation") or [None])[0]}.items() if v},
        }
    return body


class Pager:
    """Sends events, and never lets a failure to do so stop the response."""

    def __init__(self, key: str = "", post: Callable[..., Any] | None = None, severities: tuple[str, ...] = ("sev1", "sev2")):
        self.key, self.severities = key, severities
        self._post = post or self._http

    @staticmethod
    def _http(url: str, json: dict) -> Any:
        import httpx

        return httpx.post(url, json=json, timeout=15.0)

    def _ours(self, incident: Incident) -> bool:
        return any(a["source"].startswith("incidentpilot") for a in incident.alerts.values())

    def send(self, action: str, incident: Incident) -> bool:
        if not self.key or not self._ours(incident):
            return False
        if action == "trigger" and incident.severity not in self.severities:
            return False
        if action != "trigger" and not incident.paged:
            return False
        try:
            self._post(URL, json=event(self.key, action, incident)).raise_for_status()
        except Exception as exc:
            # Not the exception text: a failed request can carry the body, and the key is in it.
            log.error("could not tell PagerDuty about %s (%s)", incident.id, type(exc).__name__)
            metrics.add("incidentpilot_notifications_total", channel="pagerduty", result="failed")
            return False
        metrics.add("incidentpilot_notifications_total", channel="pagerduty", result="sent")
        return True


def waited_too_long(incident: Incident, waits: dict[str, float], now=None) -> bool:
    """Nobody has acknowledged it within its limit. Each reminder doubles the wait for the next,
    and there are at most three."""
    limit = waits.get(incident.severity)
    if limit is None or incident.status != "open" or incident.acknowledged or incident.feedback \
            or incident.escalations >= 3:
        return False
    waited = ((now or utcnow()) - parse_ts(incident.opened_at or incident.started_at)).total_seconds() / 60
    return waited >= limit * (2 ** (incident.escalations + 1) - 1)
