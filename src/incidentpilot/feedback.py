"""Learn from what responders say about a verdict.

A named culprit moves the ranker's weights one small step towards having put that commit
first, and is remembered as a bad commit in the repository's profile, exactly like a revert.
Every move is bounded: however much feedback arrives, and however wrong some of it is, no
weight can end up far from the value fitted on hundreds of past reverts.
"""

from __future__ import annotations

import math

from .ranking import FEATURES, RankerWeights, shipped_weights

RATE = 0.10
FURTHEST = 0.50         # of the shipped weight, or of a typical one if that is larger
TYPICAL = 0.40


def learn(current: RankerWeights, candidates: list[dict], culprit: str) -> RankerWeights:
    """One step of the same model that fitted the weights, on one more example. `candidates` are
    the shortlist as stored with the incident; nothing changes if the culprit is not on it."""
    rows = [c for c in candidates if c.get("features")]
    truth = next((i for i, c in enumerate(rows) if c["sha"] == culprit), None)
    if truth is None or len(rows) < 2:
        return current
    x = [[c["features"].get(name, 0.0) for name in FEATURES] for c in rows]
    w = [current.weights[name] for name in FEATURES]
    scores = [sum(a * b for a, b in zip(w, row)) for row in x]
    top = max(scores)
    p = [math.exp(s - top) for s in scores]
    total = sum(p)

    shipped, moved = shipped_weights().weights, {}
    for j, name in enumerate(FEATURES):
        expected = sum(pi * row[j] for pi, row in zip(p, x)) / total
        reach = FURTHEST * max(abs(shipped[name]), TYPICAL)
        # A step can be as large as the feature's own scale; keep any single one small too.
        step = max(-reach / 4, min(reach / 4, RATE * (x[truth][j] - expected)))
        moved[name] = max(shipped[name] - reach, min(shipped[name] + reach, w[j] + step))
    return RankerWeights(weights=moved, lag_prior_h=current.lag_prior_h, source="adjusted by feedback")
