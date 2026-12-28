"""What earlier incidents were, so the same outage is not solved from scratch twice.

What a responder said afterwards is worth more than what was guessed at the time, and is shown
that way. Matching is by words, weighted by how rare each is across everything on record.
"""

from __future__ import annotations

import math
from typing import Any, Iterable

from .models import Alert
from .ranking import terms

ENOUGH = 0.18               # share of the query's weight an incident must cover to be worth showing


def _text(i: Any) -> str:
    verdict, feedback = i.verdict or {}, i.feedback or {}
    alerts = " ".join(f"{a['title']} {a.get('description', '')}" for a in i.alerts.values())
    return " ".join([i.title, *i.services, alerts, verdict.get("root_cause", ""), verdict.get("cause", ""),
                     *verdict.get("evidence", []), feedback.get("note", "")])


def similar(incidents: Iterable[Any], query: str, exclude: str = "", limit: int = 3) -> list[tuple[float, Any]]:
    """(share of the query covered, incident), best first. Only incidents with something to teach."""
    pool = [i for i in incidents if i.id != exclude and (i.feedback or (i.verdict and i.status == "resolved"))
            and (i.feedback or {}).get("verdict") != "false_alarm"]
    wanted = terms(query)
    if not pool or not wanted:
        return []
    words = {i.id: terms(_text(i)) for i in pool}
    rarity = {t: math.log((len(pool) + 1) / (sum(t in w for w in words.values()) + 0.5)) + 0.1 for t in wanted}
    total = sum(rarity.values())
    scored = [(sum(rarity[t] for t in wanted & words[i.id]) / total * (1.0 if i.feedback else 0.8), i) for i in pool]
    scored = [s for s in scored if s[0] >= ENOUGH]
    scored.sort(key=lambda s: -s[0])
    return scored[:limit]


def show(i: Any) -> str:
    verdict, feedback = i.verdict or {}, i.feedback or {}
    lines = [f"{i.id} ({i.started_at[:16]}Z) {i.service}: {i.title}"]
    said = verdict.get("root_cause", "")
    if feedback.get("verdict") == "confirmed":
        lines.append(f"  Confirmed by a responder: {said}")
    elif feedback.get("verdict") == "wrong":
        lines.append(f"  The verdict then was wrong: {said}")
        if feedback.get("sha"):
            lines.append(f"  The real cause was commit {feedback['sha'][:10]}")
    elif said:
        lines.append(f"  Verdict, never confirmed: {said}")
    if feedback.get("note"):
        lines.append(f"  Responder's note: {feedback['note']}")
    fixed = verdict.get("remediation") or []
    if fixed and feedback.get("verdict") != "wrong":
        lines.append(f"  Recommended then: {fixed[0]}")
    return "\n".join(lines)


def recall(incidents: Iterable[Any], alert: Alert, query: str = "", exclude: str = "") -> str:
    text = query or f"{alert.service} {alert.title} {alert.description}"
    return "\n\n".join(show(i) for _, i in similar(list(incidents), text, exclude))
