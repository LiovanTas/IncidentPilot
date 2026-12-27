"""What a repository's own past says about which changes break things.

Every revert is a label: "this commit was bad", written by the people who knew. Reading a
year of them answers two questions that used to be guessed the same way for every codebase:

  * how long after landing does a bad change get noticed here? (the lag curve)
  * which parts of this tree break more often than the rest?   (area risk)

Only commit metadata and file names are read, never file contents, so this is quick and works
on a partial clone. Everything walks backwards from the repository view's `ref`: replaying an
old incident learns only from what had already happened, so the answer cannot leak in.
"""

from __future__ import annotations

import math
import os
import re
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import cached_property

from .gitctx import FIELD, REC, GitError, GitRepo
from .models import parse_ts

HISTORY_DAYS = 365
HISTORY_LIMIT = 6000

# A change undone after two weeks is usually a change of mind, not a regression.
MAX_LAG = timedelta(days=14)

# How many observations the prior is worth: a repository with few reverts leans on the lag
# curve learned from other projects, one with many speaks for itself.
LAG_PRIOR_STRENGTH = 10.0
AREA_PRIOR_STRENGTH = 20.0

# The lag curve is smoothed on a log scale: 2h against 4h matters as much as 2 days against 4.
LAG_SMOOTHING = 0.5
LAG_FLOOR = 0.05        # share kept spread evenly over MAX_LAG: unlikely, never impossible

_REVERTS_COMMIT = re.compile(r"This reverts commit ([0-9a-f]{7,40})")
_REVERTS_CL = re.compile(r"This reverts (?:CL|change) (\d{3,})", re.I)
_REVIEWED_ON = re.compile(r"^Reviewed-on: \S*?/(?:\+/)?(\d{3,})\s*$", re.M)
_FIXES = re.compile(r"^Fixes: ([0-9a-f]{7,40})\b", re.M)


@dataclass
class HistoryCommit:
    sha: str
    parents: tuple[str, ...]
    committed_at: datetime
    subject: str
    body: str
    files: list[str]
    landed_at: datetime | None = None   # when it reached the main line

    @property
    def shipped_at(self) -> datetime:
        return self.landed_at or self.committed_at

    @cached_property
    def areas(self) -> frozenset[str]:
        return frozenset(area_of(f) for f in self.files)


def area_of(path: str) -> str:
    """The part of the tree a file lives in: its directory, at most three levels deep."""
    parts = path.split("/")[:-1]
    return "/".join(parts[:3]) or "(root)"


def load_history(repo: GitRepo, days: float | None = HISTORY_DAYS,
                 limit: int | None = HISTORY_LIMIT) -> list[HistoryCommit]:
    """Commits reachable from the view's ref, newest first, dated by when they landed."""
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1"}

    def git(*args: str) -> str:
        proc = subprocess.run(["git", "-C", str(repo.path), *args], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", env=env, timeout=repo.timeout)
        if proc.returncode != 0:
            raise GitError(f"git {' '.join(args[:3])} failed: {proc.stderr.strip()[:300]}")
        return proc.stdout

    args = ["log", repo.ref, "--name-only", "--no-renames",
            f"--format={REC}%H{FIELD}%P{FIELD}%cI{FIELD}%s{FIELD}%b{FIELD}"]
    if limit:
        args.append(f"--max-count={limit}")
    if days:
        tip = parse_ts(git("log", "-1", "--format=%cI", repo.ref).strip())
        args.append(f"--since={(tip - timedelta(days=days)).isoformat()}")

    commits = []
    for record in git(*args).split(REC):
        parts = record.split(FIELD)
        if len(parts) != 6:
            continue
        sha, parents, committed, subject, body, files = parts
        commits.append(HistoryCommit(
            sha=sha.strip(), parents=tuple(parents.split()), committed_at=parse_ts(committed),
            subject=subject.strip(), body=body.strip(),
            files=[f for f in files.splitlines() if f.strip()],
        ))
    _date_by_landing(commits)
    return commits


def _date_by_landing(commits: list[HistoryCommit]) -> None:
    """A commit that came in through a merge landed when the merge did, not when written."""
    by_sha = {c.sha: c for c in commits}
    mainline, cursor = [], commits[0].sha if commits else None
    while cursor in by_sha:
        mainline.append(by_sha[cursor])
        parents = by_sha[cursor].parents
        cursor = parents[0] if parents else None
    seen: set[str] = set()
    for commit in reversed(mainline):                    # oldest first
        seen.add(commit.sha)
        commit.landed_at = commit.committed_at
        stack = list(commit.parents[1:])
        while stack:
            sha = stack.pop()
            if sha in seen or sha not in by_sha:
                continue
            seen.add(sha)
            by_sha[sha].landed_at = commit.committed_at
            stack.extend(by_sha[sha].parents)


def undone_by(commits: list[HistoryCommit]) -> list[tuple[HistoryCommit, HistoryCommit]]:
    """(bad commit, the commit that undid or fixed it) for every pair the log records."""
    by_prefix: dict[str, HistoryCommit] = {}
    by_review: dict[str, HistoryCommit] = {}
    for c in commits:
        by_prefix[c.sha[:7]] = c
        for number in _REVIEWED_ON.findall(c.body):
            by_review.setdefault(number, c)
    pairs = []
    for c in commits:
        targets = [by_prefix.get(sha[:7]) for sha in
                   _REVERTS_COMMIT.findall(c.body) + _FIXES.findall(c.body)]
        targets += [by_review.get(number) for number in _REVERTS_CL.findall(c.body)]
        for target in {t.sha: t for t in targets if t is not None}.values():
            if target.sha != c.sha and target.shipped_at <= c.shipped_at:
                pairs.append((target, c))
    return pairs


def lag_density(hours: float, lags_h: list[float]) -> float:
    """How often a bad change here is noticed about `hours` after landing, per hour."""
    if not lags_h:
        return 0.0
    at = math.log(max(hours, 1.0))      # within the first hour, all are equally suspect
    total = sum(math.exp(-0.5 * ((at - math.log(max(lag, 1.0))) / LAG_SMOOTHING) ** 2)
                for lag in lags_h)
    return total / (len(lags_h) * LAG_SMOOTHING * math.sqrt(2 * math.pi) * math.exp(at))


def blend_lags(own: float, own_count: int, prior: float) -> float:
    """This repository's curve and everyone else's, weighted by how much each has seen."""
    mixed = (own_count * own + LAG_PRIOR_STRENGTH * prior) / (own_count + LAG_PRIOR_STRENGTH)
    return (1 - LAG_FLOOR) * mixed + LAG_FLOOR / (MAX_LAG.total_seconds() / 3600)


@dataclass
class RepoProfile:
    """What was learned. Empty for a repository with no usable history, in which case every
    answer falls back to the prior."""

    commits: int = 0
    bad: int = 0
    lags_h: list[float] = field(default_factory=list)
    area_all: Counter = field(default_factory=Counter)
    area_bad: Counter = field(default_factory=Counter)

    @classmethod
    def learn(cls, commits: list[HistoryCommit], extra_bad: set[str] | None = None,
              pairs: list[tuple[HistoryCommit, HistoryCommit]] | None = None) -> "RepoProfile":
        """`extra_bad` are commits a responder confirmed as causes, which count like reverts."""
        profile = cls(commits=len(commits))
        bad: set[str] = set(extra_bad or ())
        for target, undo in (undone_by(commits) if pairs is None else pairs):
            lag = undo.shipped_at - target.shipped_at
            if lag > MAX_LAG:
                continue
            bad.add(target.sha)
            profile.lags_h.append(max(0.0, lag.total_seconds() / 3600))
        for c in commits:
            profile.area_all.update(c.areas)
            if c.sha in bad:
                profile.bad += 1
                profile.area_bad.update(c.areas)
        return profile

    # ------------------------------------------------------------------ answers

    def noticed_after(self, hours: float, prior_lags_h: list[float]) -> float:
        """Density of a bad commit being noticed `hours` after it landed."""
        return blend_lags(lag_density(hours, self.lags_h), len(self.lags_h),
                          lag_density(hours, prior_lags_h))

    def area_risk(self, files: list[str]) -> tuple[float, str]:
        """How much more often than average the touched areas get undone, as a log ratio,
        plus the riskiest area for the explanation."""
        if not self.bad or not files:
            return 0.0, ""
        base = self.bad / max(self.commits, 1)
        ratios = {}
        for area in {area_of(f) for f in files}:
            rate = (self.area_bad[area] + AREA_PRIOR_STRENGTH * base) \
                / (self.area_all[area] + AREA_PRIOR_STRENGTH)
            ratios[area] = math.log(rate / base)
        worst = max(ratios, key=ratios.get)
        return sum(ratios.values()) / len(ratios), worst
