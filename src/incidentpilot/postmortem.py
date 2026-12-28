"""The first draft of a postmortem.

It fills in what the records show and leaves the rest as questions. Why it was possible, what went
well and what to change are for the people who were there, so nothing is invented for them.
"""

from __future__ import annotations

from typing import Any

from .incidents import Incident
from .models import parse_ts

ASK = "_To be written by the team._"


def _minutes(start: str, end: str) -> float:
    return (parse_ts(end) - parse_ts(start)).total_seconds() / 60


def _at(incident: Incident, *starts: str) -> str | None:
    return next((t["at"] for t in incident.timeline if t["what"].startswith(starts)), None)


def render(incident: Incident, result: dict[str, Any] | None = None) -> str:
    """`result` is the saved outcome of the last diagnosis (`IncidentResult.to_dict`)."""
    verdict, feedback = incident.verdict or {}, incident.feedback or {}
    impact = (result or {}).get("impact") or {}
    ended = next((t["at"] for t in reversed(incident.timeline) if t["what"].startswith("Resolved")), None)
    lines = [f"# Postmortem draft: {incident.title}", "",
             f"{incident.id} · {incident.severity.upper()} · {', '.join(incident.services)}", "",
             "Drafted from the incident's own records. Check every line before sharing it.", "", "## Summary", ""]

    if feedback.get("verdict") == "false_alarm":
        lines.append("A responder marked this as a false alarm.")
    elif feedback.get("verdict") == "wrong":
        real = f" The cause was commit `{feedback['sha'][:10]}`." if feedback.get("sha") else ""
        lines.append(f"The tool's verdict was wrong, according to a responder.{real}")
        lines.append(f"It had said: {verdict.get('root_cause', 'nothing')}")
    elif verdict:
        standing = "confirmed by a responder" if feedback else "**not confirmed by anybody yet**"
        lines.append(f"{verdict['root_cause']} ({standing}; the tool was {verdict['confidence']:.0%} confident)")
    else:
        lines.append(ASK)
    if feedback.get("note"):
        lines.append(f"\nResponder's note: {feedback['note']}")

    lines += ["", "## Impact", ""]
    if impact:
        lines += [f"- About {impact['affected_users_point']:,} people "
                  f"({impact['affected_users_low']:,} to {impact['affected_users_high']:,}), an estimate: {impact['method']}",
                  f"- {impact['failed_requests']:,} failed requests, {impact['error_budget_burn_pct']}% of the 30-day error budget",
                  "- Both as of the last diagnosis, so low if it went on for longer."]
    else:
        lines.append(ASK)

    lines += ["", "## How long things took", "", "| | Minutes after it began |", "| --- | --- |"]
    for label, when in (("Opened", incident.opened_at or _at(incident, "Opened")),
                        ("First verdict", _at(incident, "Verdict")),
                        ("Acknowledged", (incident.acknowledged or {}).get("at")), ("Resolved", ended)):
        lines.append(f"| {label} | {f'{_minutes(incident.started_at, when):.0f}' if when else 'not recorded'} |")

    lines += ["", "## Timeline (UTC)", "", f"- {parse_ts(incident.started_at):%Y-%m-%d %H:%M} It began"]
    lines += [f"- {parse_ts(t['at']):%Y-%m-%d %H:%M} {t['what']}" for t in incident.timeline]

    lines += ["", "## Root cause", "", verdict.get("reasoning") or ASK]
    if verdict.get("evidence"):
        lines += ["", *(f"- {e}" for e in verdict["evidence"])]
    dropped = [h["statement"] for h in verdict.get("hypotheses") or [] if h.get("status") == "refuted"]
    if dropped or verdict.get("ruled_out"):
        lines += ["", "Considered and ruled out:", "", *(f"- {d}" for d in dropped or verdict["ruled_out"])]

    lines += ["", "## Questions for the team", "",
              *(f"### {q}\n\n{ASK}\n" for q in (
                  "Why was this change or condition able to reach production?",
                  "What would have caught it sooner?",
                  "What went well, and where did we get lucky?",
                  "What will change, who owns it, and by when?"))]
    return "\n".join(lines).rstrip() + "\n"
