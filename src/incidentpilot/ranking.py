"""Rank suspects by evidence that adapts to the incident and to the repository.

The first ranker (`gitctx.rank_candidates`, kept as the control arm) adds four signals with
fixed weights. This one asks what each piece of evidence is worth *here*:

  words    a term shared with the alert counts by how rare it is among this window's commits
  timing   judged on a tight curve when telemetry dates the onset, and on this repository's
           own notice-the-problem lag when the alert is only somebody's report
  area     how often the touched parts of this tree have been undone before
  size, inert, pattern   the shape of the change
  reach    whether the change can touch the alerting service at all, when a service map exists

The result is a probability for each suspect and one for "no commit did this". The weights in
`ranker_weights.json` were fitted on past reverts (`eval/fit_ranker.py`), not typed in, and
`feedback.py` moves them as responders confirm or correct verdicts.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from .deploys import Shipping, date_by_deploy
from .gitctx import RISK_PATTERNS, GitError, GitRepo, collect_candidates, services_for_files
from .history import RepoProfile, load_history
from .ingest import alert_keywords
from .models import Alert, CommitCandidate

Weigh = Callable[[list[CommitCandidate]], dict[str, tuple[float, list[str]]]]

WEIGHTS_PATH = Path(__file__).resolve().parent / "ranker_weights.json"
FEATURES = ("timing", "words", "area", "size", "inert", "pattern")

# Roughly 70% of outages come from changes to a live system (Google, Site Reliability
# Engineering, ch. 1). The rest is the starting probability that no commit is to blame.
PRIOR_NO_COMMIT = 0.30

# Given that a commit did cause it, where was that commit? The first three keep the ratio the
# first ranker used for the same distinction (1 : 0.55 : 0.45); "elsewhere" allows for a service
# map with a missing edge.
REACH_GIVEN_CAUSE = {"service": 0.49, "dependency": 0.27, "shared": 0.21, "elsewhere": 0.03}

SHORTLIST_MASS = 0.95       # stop once this much of the probability is on the list
SHORTLIST_MIN = 5
SPARSE_WINDOW = 5           # fewer suspects than this and the window is widened
MAX_LOOKBACK_HOURS = 336.0

_FIELD_WEIGHT = {"subject": 1.0, "path": 0.7, "body": 0.5}
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9]*|\d{2,}")
_CAMEL = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")
_STOP = frozenset(
    "the and for with this that has have had from are was were is in on of to a an it its as at by "
    "be been but not or if so do does did can cannot will would should could than then when while "
    "which who what where why how all any some more most other into over under after before our "
    "we us you your they them their there here also just only very may might must still now "
    "alert service".split())

# Changes that cannot take production down: documentation, tests, project paperwork.
_INERT = re.compile(
    r"(^|/)(docs?|man|testdata|tests?|__tests__|e2e|integration)(/|$)"
    r"|\.(md|rst|adoc)$|_test\.\w+$|\.(test|spec)\.\w+$|(^|/)test_[^/]+$"
    r"|(^|/)(AUTHORS|CONTRIBUTORS|MAINTAINERS|LICENSE|CODEOWNERS|CHANGELOG|\.mailmap)[^/]*$", re.I)
_ABOUT_TESTS_OR_DOCS = frozenset({"test", "doc", "document", "builder", "longtest", "flak", "flaky"})


# ------------------------------------------------------------------------- weights


@dataclass(frozen=True)
class RankerWeights:
    weights: dict[str, float]
    lag_prior_h: tuple[float, ...]
    source: str = "shipped"         # shipped | adjusted by feedback


@lru_cache(maxsize=1)
def shipped_weights() -> RankerWeights:
    data = json.loads(WEIGHTS_PATH.read_text(encoding="utf-8"))
    return RankerWeights(weights=data["weights"], lag_prior_h=tuple(data["lag_prior_h"]))


# --------------------------------------------------------------------------- words


def stem(word: str) -> str:
    """Enough stemming to match 'timeouts' with 'timeout' and 'caching' with 'cache'."""
    word = word.lower()
    for suffix in ("ations", "ation", "ings", "ing", "ies", "ers", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            word = word[: -len(suffix)] + ("y" if suffix == "ies" else "")
            break
    return word[:-1] if len(word) > 4 and word.endswith("e") else word


def terms(text: str) -> set[str]:
    """Stems of every word, with identifiers also split: 'DB_POOL_SIZE' and 'queuePool' both
    yield 'pool'."""
    out: set[str] = set()
    for word in _WORD.findall(text):
        for piece in {word, *_CAMEL.findall(word)}:
            if len(piece) > 2 and piece.lower() not in _STOP:
                out.add(stem(piece))
    return out


def alert_terms(alert: Alert) -> set[str]:
    """The alert's words, minus the repository's own name: it is on every path in the tree and
    says nothing about which commit is guilty."""
    text = " ".join([alert.service, alert.title, alert.description, *alert.labels.values()])
    return terms(text) - terms(alert.labels.get("repo", ""))


@dataclass
class _Words:
    evidence: list[float]
    matched: list[list[tuple[str, int]]]    # per commit: (term, commits sharing it), rarest first


def _word_evidence(wanted: set[str], commits: list[CommitCandidate]) -> _Words:
    found: list[dict[str, float]] = []
    counts: dict[str, int] = {}
    for c in commits:
        path_weight = _FIELD_WEIGHT["path"] * min(1.0, math.sqrt(20 / max(len(c.files), 1)))
        hits: dict[str, float] = {}
        for weight, text in ((_FIELD_WEIGHT["subject"], c.subject), (path_weight, " ".join(c.files)),
                             (_FIELD_WEIGHT["body"], c.body)):
            for term in terms(text) & wanted:
                hits[term] = max(hits.get(term, 0.0), weight)
        found.append(hits)
        for term in hits:
            counts[term] = counts.get(term, 0) + 1
    rarity = {t: math.log((len(commits) + 1) / (n + 0.5)) for t, n in counts.items()}
    return _Words(
        evidence=[sum(rarity[t] * w for t, w in hits.items()) for hits in found],
        matched=[sorted(((t, counts[t]) for t in hits), key=lambda tn: tn[1]) for hits in found],
    )


# -------------------------------------------------------------------------- timing


def onset_certainty(alert: Alert) -> float:
    """How far to trust the start time. Telemetry dates an onset; a person describing a problem
    dates when they wrote it down. A detector's range widens it back towards doubt."""
    width = alert.metrics.get("onset_range_minutes")
    if width is not None:
        return 1.0 / (1.0 + width / 120.0)
    measured = [k for k in alert.metrics if k not in ("duration_minutes", "threshold")]
    return 1.0 if measured else 0.0


def _timing(hours: float, certainty: float, profile: RepoProfile, lag_prior: tuple[float, ...]) -> float:
    """Log-density of a cause landing this long before the onset."""
    hours = max(hours, 0.0)
    # With a measured onset most causes are hours old, and some are slow burns: a leak, a
    # nightly job, a cache that takes days to turn over.
    sharp = 0.8 * math.exp(-hours / 8.0) / 8.0 + 0.2 * math.exp(-hours / 48.0) / 48.0
    if certainty >= 1.0:
        return math.log(sharp)
    return math.log(certainty * sharp
                    + (1.0 - certainty) * profile.noticed_after(hours, list(lag_prior)))


# ----------------------------------------------------------------- per-commit features


def commit_features(alert: Alert, commits: list[CommitCandidate], profile: RepoProfile,
                    lag_prior: tuple[float, ...]) -> tuple[list[dict[str, float]], _Words]:
    wanted = alert_terms(alert)
    words = _word_evidence(wanted, commits)
    certainty = onset_certainty(alert)
    tests_matter = bool(wanted & _ABOUT_TESTS_OR_DOCS)
    out = []
    for commit, evidence in zip(commits, words.evidence):
        hours = (alert.started_at - commit.shipped_at).total_seconds() / 3600.0
        blob = " ".join([commit.subject, *commit.files]).lower()
        inert = bool(commit.files) and all(_INERT.search(f) for f in commit.files)
        out.append({
            "timing": _timing(hours, certainty, profile, lag_prior),
            "words": math.log1p(evidence),
            "area": profile.area_risk(commit.files)[0],
            "size": math.log1p(len(commit.files)),
            "inert": 1.0 if inert and not tests_matter else 0.0,
            "pattern": max((w for p, w in RISK_PATTERNS.values() if re.search(p, blob)), default=0.0),
        })
    return out, words


# --------------------------------------------------------------------------- reach


def _reach(commit: CommitCandidate, alert: Alert, topology: dict) -> str:
    services = topology.get("services", {})
    spec = services[alert.service]

    def touches(prefixes: list[str]) -> bool:
        return any(f.startswith(p) for f in commit.files for p in prefixes)

    if touches(spec.get("paths", [])):
        return "service"
    if any(touches(services.get(d, {}).get("paths", [])) for d in spec.get("depends_on", [])):
        return "dependency"
    if touches(topology.get("shared_paths", [])):
        return "shared"
    return "elsewhere"


# ------------------------------------------------------------------------- ranking


@dataclass
class Ranking:
    candidates: list[CommitCandidate]
    none_probability: float | None      # None from the static ranker, which has no such notion
    lookback_hours: float
    considered: int
    basis: dict[str, Any] = field(default_factory=dict)


def _timing_ratios(alert: Alert, features: list[dict[str, float]], lookback_hours: float,
                   profile: RepoProfile, weights: RankerWeights) -> list[float]:
    """How much likelier a cause is than a bystander to have landed when each commit did.
    Bystanders land evenly across the window, so a window holding only old commits scores below
    one everywhere, and that pushes the answer towards "no commit"."""
    certainty = onset_certainty(alert)
    # The fitted weight discounts timing for how loosely people report when a problem began.
    # A measured onset needs no such discount.
    w = certainty + (1.0 - certainty) * weights.weights["timing"]
    steps = 48
    even = sum(math.exp(w * _timing((i + 0.5) * lookback_hours / steps, certainty, profile,
                                    weights.lag_prior_h)) for i in range(steps)) / steps
    return [math.exp(w * f["timing"]) / even for f in features]


def _other_ratios(features: list[dict[str, float]], weights: RankerWeights) -> list[float]:
    """Everything except timing, relative to the average commit in this window."""
    scores = [sum(weights.weights[k] * f[k] for k in FEATURES if k != "timing") for f in features]
    top = max(scores)
    values = [math.exp(s - top) for s in scores]
    mean = sum(values) / len(values)
    return [v / mean for v in values]


def rank(alert: Alert, commits: list[CommitCandidate], topology: dict, profile: RepoProfile,
         weights: RankerWeights, lookback_hours: float = 72.0) -> tuple[list[CommitCandidate], float]:
    """Give every commit its probability of being the cause, best first, and return the
    probability that none of them is."""
    eligible = [c for c in commits
                if alert.started_at - c.shipped_at >= -timedelta(minutes=_grace_minutes(alert))]
    in_time = {id(c) for c in eligible}
    for c in commits:
        c.services = services_for_files(c.files, topology)
        if id(c) not in in_time:
            c.score, c.signals, c.rationale = 0.0, {}, ["landed after the alert fired"]
    if not eligible:
        return sorted(commits, key=lambda c: -c.shipped_at.timestamp()), 1.0

    features, words = commit_features(alert, eligible, profile, weights.lag_prior_h)

    mapped = alert.service in topology.get("services", {})
    reach = [_reach(c, alert, topology) for c in eligible] if mapped else ["unknown"] * len(eligible)
    ratio = [1.0] * len(eligible)
    if mapped:
        # How much likelier a cause is to sit there than a bystander from this same window.
        n = len(eligible)
        for i, where in enumerate(reach):
            bystanders = (reach.count(where) + 0.5) / (n + 0.5 * len(REACH_GIVEN_CAUSE))
            ratio[i] = REACH_GIVEN_CAUSE[where] / bystanders
    joint = [(1.0 - PRIOR_NO_COMMIT) / len(eligible) * t * o * r for t, o, r in
             zip(_timing_ratios(alert, features, lookback_hours, profile, weights),
                 _other_ratios(features, weights), ratio)]
    total = sum(joint) + PRIOR_NO_COMMIT

    freshest = max(f["timing"] for f in features)
    for c, f, p, where, hits in zip(eligible, features, joint, reach, words.matched):
        c.score = round(max(p / total, 0.0001), 4)
        c.features = {k: round(v, 4) for k, v in f.items()}
        c.signals = {
            "recency": round(math.exp(f["timing"] - freshest), 4),
            "ownership": {"service": 1.0, "dependency": 0.55, "shared": 0.45}.get(where, 0.0),
            "keyword": round(1.0 - math.exp(-f["words"]), 4),
            "risk": round(min(1.0, max(0.0, 0.5 + 0.35 * f["area"])), 4),
        }
        c.rationale = _explain(c, alert, f, where, hits, len(eligible), profile, topology)
    commits.sort(key=lambda c: (-c.score, -c.shipped_at.timestamp()))
    return commits, round(PRIOR_NO_COMMIT / total, 4)


def _grace_minutes(alert: Alert) -> float:
    """Clocks and alert start times are rough, so a commit may land slightly 'after' onset. A
    detector says how rough; otherwise allow half an hour."""
    width = alert.metrics.get("onset_range_minutes")
    return 30.0 if width is None else min(30.0, 2.0 + width / 2)


def _explain(commit: CommitCandidate, alert: Alert, features: dict[str, float], where: str,
             hits: list[tuple[str, int]], n: int, profile: RepoProfile, topology: dict) -> list[str]:
    hours = max((alert.started_at - commit.shipped_at).total_seconds() / 3600.0, 0.0)
    notes = [f"landed {hours * 60:.0f}m before onset" if hours <= 2
             else f"landed {hours:.1f}h before onset"]
    if where == "service":
        notes.append(f"changes {alert.service} itself")
    elif where == "dependency":
        notes.append(f"changes something {alert.service} depends on: {', '.join(commit.services)}")
    elif where == "shared":
        notes.append("changes shared code every service uses")
    elif where == "elsewhere":
        notes.append(f"changes nothing {alert.service} is known to use")
    rare = [(t, k) for t, k in hits if k <= max(3, n // 5)][:4]
    if rare:
        notes.append("shares uncommon words with the alert: "
                     + ", ".join(f"{t} (in {k} of {n})" for t, k in rare))
    ratio, worst = profile.area_risk(commit.files)
    if math.exp(ratio) >= 1.25 and profile.area_bad[worst]:
        notes.append(f"{worst} gets undone {math.exp(ratio):.1f}x as often as average here")
    if features["inert"]:
        notes.append("only documentation or tests")
    return notes


# ------------------------------------------------------------------- the whole step

_profiles: dict[tuple[str, str, int], RepoProfile] = {}


def profile_for(repo: GitRepo, confirmed: frozenset[str] = frozenset()) -> RepoProfile:
    """The repository's profile as of the view's ref, cached: many alerts share one."""
    try:
        sha = repo._run("rev-parse", repo.ref).strip()
        key = (str(repo.path), sha, hash(confirmed))
        if key not in _profiles:
            if len(_profiles) >= 32:
                _profiles.pop(next(iter(_profiles)))
            _profiles[key] = RepoProfile.learn(load_history(repo), extra_bad=set(confirmed))
        return _profiles[key]
    except GitError:
        return RepoProfile()        # ranking still works, just without local history


def rank_window(repo: GitRepo, alert: Alert, topology: dict, lookback_hours: float, limit: int,
                weights: RankerWeights | None = None, confirmed: frozenset[str] = frozenset(),
                shipped: Shipping | None = None, weigh: Weigh | None = None) -> Ranking:
    """Collect the window's commits, rank them, and cut the list where the evidence runs out.

    With deploys on record (`shipped`), commits count from when they went live. `weigh` is what
    telemetry has to say about each one (`investigate.weigh`)."""
    weights = weights or shipped_weights()
    commits = repo.commits_in_window(alert, lookback_hours)
    window = lookback_hours
    while len(commits) < SPARSE_WINDOW and window < MAX_LOOKBACK_HOURS:
        window = min(window * 2, MAX_LOOKBACK_HOURS)
        commits = repo.commits_in_window(alert, window)
    merged = {c.sha for c in commits}
    if shipped:
        commits = date_by_deploy(repo, commits, shipped, topology,
                                 alert.started_at - timedelta(hours=window))
    profile = profile_for(repo, confirmed)
    ranked, none = rank(alert, commits, topology, profile, weights, window)
    ranked = [c for c in ranked if c.score > 0]
    if weigh and ranked:
        none = _reweigh(ranked, none, weigh(ranked))
    certainty = onset_certainty(alert)
    return Ranking(
        candidates=shortlist(ranked, limit), none_probability=none, lookback_hours=window,
        considered=len(ranked),
        basis={
            "timing": "measured onset" if certainty >= 0.5 else "reported, so timing counts for less",
            "history_commits": profile.commits, "history_undone": profile.bad,
            "weights": weights.source,
            **({"dated_by": "deploy", "merged_not_deployed": len(merged - {c.sha for c in commits})}
               if shipped else {}),
        },
    )


def _reweigh(ranked: list[CommitCandidate], none: float,
             told: dict[str, tuple[float, list[str]]]) -> float:
    """Multiply telemetry's opinion into the odds, best first again. Returns the new probability
    that no commit is to blame: evidence against every suspect is evidence for that."""
    for c in ranked:
        ratio, why = told.get(c.sha, (1.0, []))
        c.score *= ratio
        c.rationale = [*why, *c.rationale]
    total = sum(c.score for c in ranked) + none
    for c in ranked:
        c.score = round(max(c.score / total, 0.0001), 4)
    ranked.sort(key=lambda c: (-c.score, -c.shipped_at.timestamp()))
    return round(none / total, 4)


def rank_static(repo: GitRepo, alert: Alert, topology: dict, lookback_hours: float,
                limit: int) -> Ranking:
    """The control arm, in the same shape."""
    found = collect_candidates(repo, alert, topology, alert_keywords(alert), lookback_hours, limit)
    return Ranking(candidates=found, none_probability=None, lookback_hours=lookback_hours,
                   considered=len(found), basis={"weights": "static"})


def shortlist(ranked: list[CommitCandidate], limit: int) -> list[CommitCandidate]:
    """Enough suspects to hold 95% of the probability placed on commits, within limits."""
    target = SHORTLIST_MASS * sum(c.score for c in ranked)
    held = 0.0
    for i, c in enumerate(ranked, 1):
        held += c.score
        if held >= target and i >= SHORTLIST_MIN:
            return ranked[: min(i, limit)]
    return ranked[:limit]
