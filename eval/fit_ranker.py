"""Fit the adaptive ranker's weights on past reverts, and test them on a repository it never saw.

Two kinds of labelled example, both written by the people who knew:

  reverts   an onset, a window of commits, and the one that was undone. Few say why, so these
            teach timing, area, size and shape, and very little about words.
  blames    a later fix whose message describes a symptom and names the commit that caused it
            ("regression introduced in abc123"). Often found months later, so timing is
            neutralised: every commit in the window is given the same age. These teach words.

The weights are the ones that make the guilty commit most probable across all of them (a
conditional logit).

What keeps the result honest:

  * golang/go is never used for fitting. It is the held-out test, scored only with --holdout.
  * The fifteen incidents of the published real-world suite are excluded from fitting.
  * Each example's repository profile is learned only from commits that landed before its onset.
  * The six fitting repositories are also scored leave-one-out: each by weights from the others.
  * The static ranker is scored on exactly the same inputs.
  * A fix is written once the cause is known, so blame text is more precise than a real alert
    and probably flatters the word weight. The held-out reverts are what test it.

Only metadata and file names are read, so this runs offline on the existing clones. That also
means change size in lines is unknown to both rankers here.

    py -3.13 eval/fit_ranker.py              # cross-validate on the fitting repositories
    py -3.13 eval/fit_ranker.py --write      # and save the weights
    py -3.13 eval/fit_ranker.py --holdout    # score the saved weights on golang/go
"""

from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import pickle
import random
import re
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "src"), str(HERE / "realworld")]

import build as rw  # noqa: E402  (the real-world builder: same text cleaning, same timing rules)
from incidentpilot import history, ranking  # noqa: E402
from incidentpilot.gitctx import GitRepo, rank_candidates  # noqa: E402
from incidentpilot.ingest import alert_keywords  # noqa: E402
from incidentpilot.models import Alert, CommitCandidate  # noqa: E402

FIT_REPOS = ("prometheus", "moby", "grafana", "etcd", "containerd", "consul")
HELD_OUT = "go"
REVERT = re.compile(r"\b(revert|rollback|back out)", re.I)
BLAMES = re.compile(r"\b(?:introduc\w+|regress\w+|broke\w*|caused|since|fix(?:es|ed)?|after|due to|"
                    r"bug in|missed in)\b[^.\n]{0,60}?\b(?=[0-9a-f]*\d)([0-9a-f]{7,40})\b", re.I)
# grafana and moby have the most examples; splitting them keeps every process equally busy.
PARTS = {"grafana": 4, "moby": 3, "consul": 2, "go": 4}
CACHE = HERE / "results" / "cache"
L2 = 1.0
LAG_QUANTILES = 60
SHORTLIST = 12


@dataclass
class Example:
    repo: str
    sha: str
    kind: str                   # revert | blame
    has_reason: bool
    features: np.ndarray        # commits x FEATURES; the timing column is filled in later
    hours: np.ndarray           # landed this long before the onset
    own_lag: np.ndarray         # this repository's own lag curve at those hours...
    lag_count: int              # ...and how many reverts it rests on
    truth: int
    static_rank: int | None


# ------------------------------------------------------------------------ extraction


def _suite_shas() -> set[str]:
    return {r["ground_truth_sha"] for r in json.loads(rw.OUT.read_text(encoding="utf-8"))}


def load(name: str) -> list[history.HistoryCommit]:
    """The repository's whole history, oldest first. Parsing it takes most of the time, so it is
    kept, keyed by the exact commit and the exact code that read it."""
    path = rw.REPOS_DIR / name
    code = hashlib.sha256(Path(history.__file__).read_bytes()).hexdigest()[:10]
    cached = CACHE / f"{name}-{rw.git(path, 'rev-parse', 'HEAD').strip()[:12]}-{code}.pkl"
    if cached.exists():
        return pickle.loads(cached.read_bytes())
    commits = history.load_history(GitRepo(path, timeout=600), days=None, limit=None)
    commits.sort(key=lambda c: c.shipped_at)
    CACHE.mkdir(parents=True, exist_ok=True)
    partial = cached.with_suffix(".tmp")
    partial.write_bytes(pickle.dumps(commits, protocol=pickle.HIGHEST_PROTOCOL))
    partial.replace(cached)
    return commits


def _warm_cache(name: str) -> None:
    load(name)


def _revert_cases(commits, pairs, skip):
    """(guilty, onset, window start, window end, alert text)"""
    seen = set()
    for target, undo in pairs:
        lag = undo.shipped_at - target.shipped_at
        if not REVERT.search(undo.subject) or REVERT.search(target.subject):
            continue
        if not rw.MIN_TIME_TO_REVERT <= lag <= rw.MAX_TIME_TO_REVERT:
            continue
        if target.sha in skip or target.sha in seen or len(target.parents) > 1:
            continue
        seen.add(target.sha)
        onset = undo.shipped_at - rw.ONSET_BEFORE_REVERT
        yield target, undo, onset, rw.clean_reason(undo.body)


def _blame_cases(commits, skip):
    by_prefix = {c.sha[:7]: c for c in commits}
    seen = set()
    for fix in commits:
        if REVERT.search(fix.subject) or history._REVERTS_COMMIT.search(fix.body):
            continue
        for sha in BLAMES.findall(fix.body):
            target = by_prefix.get(sha[:7])
            if target is None or not target.sha.startswith(sha) or target.sha in skip | seen:
                continue
            if len(target.parents) > 1 or target.shipped_at >= fix.shipped_at:
                continue
            text = rw.clean_reason(fix.body)
            if len(text) < rw.MIN_REASON_CHARS or not rw.describes_symptom(text):
                continue
            seen.add(target.sha)
            yield target, fix, target.shipped_at + timedelta(hours=rw.LOOKBACK_HOURS / 2), text
            break


def extract(name: str, part: int = 0, parts: int = 1) -> list[Example]:
    commits = load(name)
    times = [c.shipped_at for c in commits]
    pairs = sorted(history.undone_by(commits), key=lambda p: p[1].shipped_at)
    undo_times = [undo.shipped_at for _, undo in pairs]
    skip = _suite_shas()

    cases = [("revert", *case) for case in _revert_cases(commits, pairs, skip)]
    cases += [("blame", *case) for case in _blame_cases(commits, skip)]
    examples = []
    for kind, target, undo, onset, text in cases[part::parts]:
        lo = bisect.bisect_left(times, onset - timedelta(hours=rw.LOOKBACK_HOURS))
        hi = bisect.bisect_right(times, onset + timedelta(minutes=30))
        window = [c for c in commits[lo:hi] if len(c.parents) <= 1 and c is not undo]
        if len(window) < rw.MIN_WINDOW_COMMITS or target not in window:
            continue
        if kind == "revert" and undo.shipped_at <= onset + timedelta(minutes=30):
            continue

        if rw.leaks_answer(text, target.subject):
            text = ""
        if kind == "blame" and not text:
            continue
        alert = Alert(fingerprint=undo.sha, source="generic", service=name, severity="sev2",
                      title=(text.splitlines() or [""])[0][:120], description=text[:1500],
                      started_at=onset, labels={"repo": name})

        # Only what had already happened when the problem was reported.
        past = commits[bisect.bisect_left(times, onset - timedelta(days=history.HISTORY_DAYS)):hi]
        past = past[-history.HISTORY_LIMIT:]
        known = pairs[bisect.bisect_left(undo_times, past[0].shipped_at):
                      bisect.bisect_right(undo_times, onset)]
        profile = history.RepoProfile.learn(past, pairs=known)

        same_age = onset - timedelta(hours=24)
        candidates = [CommitCandidate(sha=c.sha, author="", authored_at=c.committed_at,
                                      subject=c.subject, body=c.body, files=c.files,
                                      landed_at=c.landed_at if kind == "revert" else same_age)
                      for c in window]
        rows, _ = ranking.commit_features(alert, candidates, profile, (1.0,))
        hours = np.array([max((onset - c.shipped_at).total_seconds() / 3600, 0.0)
                          for c in candidates])
        static = [c.sha for c in rank_candidates(alert, list(candidates), {}, alert_keywords(alert))
                  if c.score > 0]
        examples.append(Example(
            repo=name, sha=target.sha, kind=kind, has_reason=bool(text),
            features=np.array([[r[f] for f in ranking.FEATURES] for r in rows]),
            hours=hours, lag_count=len(profile.lags_h),
            own_lag=np.array([history.lag_density(h, profile.lags_h) for h in hours]),
            truth=window.index(target),
            static_rank=static.index(target.sha) + 1 if target.sha in static else None,
        ))
    return examples


def usable_lags(name: str) -> list[float]:
    """Hours from landing to revert, for every revert the timing rules accept."""
    out = []
    for target, undo in history.undone_by(load(name)):
        lag = undo.shipped_at - target.shipped_at
        if REVERT.search(undo.subject) and rw.MIN_TIME_TO_REVERT <= lag <= rw.MAX_TIME_TO_REVERT:
            out.append(lag.total_seconds() / 3600)
    return out


def extract_all(pool: ProcessPoolExecutor, names: tuple[str, ...]) -> dict[str, list[Example]]:
    list(pool.map(_warm_cache, names))
    jobs = {n: [pool.submit(extract, n, i, PARTS.get(n, 1)) for i in range(PARTS.get(n, 1))]
            for n in names}
    return {n: [e for job in parts for e in job.result()] for n, parts in jobs.items()}


def strict_shas() -> set[str]:
    """The held-out incidents that also pass every rule of the published suite, minus the ten
    already in it."""
    selected, _ = rw.mine(HELD_OUT, rw.REPOS_DIR / HELD_OUT, per_repo=10_000)
    return {r["ground_truth_sha"] for r in selected} - _suite_shas()


# --------------------------------------------------------------------------- fitting


def lag_prior(lags: list[float]) -> list[float]:
    return [round(float(q), 2) for q in np.quantile(lags, np.linspace(0, 1, LAG_QUANTILES))]


def design(ex: Example, prior: list[float]) -> np.ndarray:
    """The feature matrix with the timing column computed exactly as the ranker computes it."""
    at = np.log(np.maximum(ex.hours, 1.0))[:, None]
    logs = np.log(np.maximum(prior, 1.0))[None, :]
    s = history.LAG_SMOOTHING
    from_prior = (np.exp(-0.5 * ((at - logs) / s) ** 2).mean(axis=1)
                  / (s * np.sqrt(2 * np.pi) * np.exp(at[:, 0])))
    x = ex.features.copy()
    x[:, ranking.FEATURES.index("timing")] = np.log(
        history.blend_lags(ex.own_lag, ex.lag_count, from_prior))
    return x


def fit(examples: list[Example], prior: list[float]) -> np.ndarray:
    """Newton's method on the penalised conditional log-likelihood. It is concave, so there is
    one answer and no learning rate to choose."""
    xs = [(design(ex, prior), ex.truth) for ex in examples]
    w = np.zeros(len(ranking.FEATURES))
    for _ in range(50):
        grad, hess = -L2 * w, L2 * np.eye(len(w))
        for x, truth in xs:
            u = x @ w
            p = np.exp(u - u.max())
            p /= p.sum()
            mean = p @ x
            grad += x[truth] - mean
            hess += (x * p[:, None]).T @ x - np.outer(mean, mean)
        step = np.linalg.solve(hess, grad)
        w += step
        if np.abs(step).max() < 1e-8:
            break
    return w


def truth_rank(ex: Example, w: np.ndarray, prior: list[float]) -> int:
    u = design(ex, prior) @ w
    # Ties go against us: a commit only outranks what it strictly beats.
    return int((u >= u[ex.truth]).sum())


# --------------------------------------------------------------------------- scoring


def summary(ranks: list[int | None]) -> dict[str, float]:
    n = len(ranks)
    return {"n": n, "top1": sum(r == 1 for r in ranks if r), "top3": sum(r <= 3 for r in ranks if r),
            "recall": sum(r <= SHORTLIST for r in ranks if r),
            "mrr": sum(1 / r for r in ranks if r and r <= SHORTLIST) / n}


def compare(label: str, static: list[int | None], adaptive: list[int]) -> None:
    for name, ranks in (("static", static), ("adaptive", adaptive)):
        s = summary(ranks)
        print(f"  {label:26s} {name:9s} n={s['n']:<4d} top-1 {s['top1'] / s['n']:6.1%}  top-3 "
              f"{s['top3'] / s['n']:6.1%}  in top {SHORTLIST} {s['recall'] / s['n']:6.1%}  MRR {s['mrr']:.3f}")


def bootstrap(static: list[int | None], adaptive: list[int], rounds: int = 5000) -> tuple[float, float, float]:
    """95% interval for the MRR gain, resampling incidents."""
    def rr(r: int | None) -> float:
        return 1 / r if r and r <= SHORTLIST else 0.0

    gains = [rr(a) - rr(s) for s, a in zip(static, adaptive)]
    rng = random.Random(0)
    means = sorted(sum(rng.choices(gains, k=len(gains))) / len(gains) for _ in range(rounds))
    return sum(gains) / len(gains), means[int(0.025 * rounds)], means[int(0.975 * rounds)]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--write", action="store_true", help="save the fitted weights")
    parser.add_argument("--holdout", action="store_true", help="score the saved weights on golang/go")
    args = parser.parse_args()
    started = time.perf_counter()

    if args.holdout:
        saved = ranking.shipped_weights()
        w = np.array([saved.weights[f] for f in ranking.FEATURES])
        prior = list(saved.lag_prior_h)
        with ProcessPoolExecutor(PARTS[HELD_OUT] + 1) as pool:
            strict = pool.submit(strict_shas)
            examples = extract_all(pool, (HELD_OUT,))[HELD_OUT]
            strict = strict.result()
        reverts = [e for e in examples if e.kind == "revert"]
        groups = {
            "passes the suite's rules": [e for e in reverts if e.sha in strict],
            "with a stated reason": [e for e in reverts if e.has_reason],
            "every usable revert": reverts,
        }
        print("golang/go, never used for fitting:")
        for label, group in groups.items():
            if not group:
                print(f"  {label}: none")
                continue
            static, adaptive = [e.static_rank for e in group], [truth_rank(e, w, prior) for e in group]
            compare(label, static, adaptive)
            gain, lo, hi = bootstrap(static, adaptive)
            print(f"  {'':26s} MRR gain {gain:+.3f}  (95% interval {lo:+.3f} to {hi:+.3f})")
        print(f"{time.perf_counter() - started:.0f}s")
        return 0

    with ProcessPoolExecutor(10) as pool:
        extracted = extract_all(pool, FIT_REPOS)
        lags = dict(zip(FIT_REPOS, pool.map(usable_lags, FIT_REPOS)))
    everything = [e for examples in extracted.values() for e in examples]
    for kind in ("revert", "blame"):
        group = [e for e in everything if e.kind == kind]
        print(f"{len(group)} {kind}s, {sum(e.has_reason for e in group)} with text")

    print("\nleave one repository out:")
    results: dict[str, tuple[list, list]] = {"revert": ([], []), "blame": ([], [])}
    for held in FIT_REPOS:
        prior = lag_prior([h for r in FIT_REPOS if r != held for h in lags[r]])
        w = fit([e for e in everything if e.repo != held], prior)
        for kind, (static, adaptive) in results.items():
            group = [e for e in extracted[held] if e.kind == kind]
            s, a = [e.static_rank for e in group], [truth_rank(e, w, prior) for e in group]
            if group:
                compare(f"{held} {kind}s", s, a)
            static += s
            adaptive += a
    for kind, (static, adaptive) in results.items():
        compare(f"all {kind}s", static, adaptive)
        gain, lo, hi = bootstrap(static, adaptive)
        print(f"  {'':26s} MRR gain {gain:+.3f}  (95% interval {lo:+.3f} to {hi:+.3f})")

    prior = lag_prior([h for r in FIT_REPOS for h in lags[r]])
    w = fit(everything, prior)
    print("\nweights fitted on all six:")
    for name, value in zip(ranking.FEATURES, w):
        print(f"  {name:8s} {value:+.3f}")
    if args.write:
        ranking.WEIGHTS_PATH.write_text(json.dumps({
            "weights": {f: round(float(v), 4) for f, v in zip(ranking.FEATURES, w)},
            "lag_prior_h": prior,
            "fitted_on": {r: len(extracted[r]) for r in FIT_REPOS},
            "fitted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "note": "Conditional logit over past reverts and blamed commits. Built by eval/fit_ranker.py --write.",
        }, indent=1) + "\n", encoding="utf-8")
        print(f"\nwrote {ranking.WEIGHTS_PATH}")
    print(f"{time.perf_counter() - started:.0f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
