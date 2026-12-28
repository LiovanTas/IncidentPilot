"""When code reached production, which is rarely when it was merged.

A commit can wait days for a deploy, and one that is merged but not deployed cannot have broken
anything. Given the deploys on record this works out what each one carried, dates commits by the
deploy that shipped them, and sets aside the ones that had not shipped.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime

from .changes import ChangeEvent
from .gitctx import GitError, GitRepo, services_for_files
from .models import CommitCandidate

log = logging.getLogger("incidentpilot.deploys")

MAX_CARRIED = 500           # commits read from one deploy


@dataclass
class Shipping:
    """What the deploys on record say about commits. Empty when no deploy names a commit."""

    carried: dict[str, list[ChangeEvent]] = field(default_factory=dict)     # sha -> deploys, oldest first
    waiting: dict[str, frozenset[str]] = field(default_factory=dict)        # service -> shas not yet live there

    def __bool__(self) -> bool:
        return bool(self.carried or self.waiting)

    def deploy_of(self, commit: CommitCandidate) -> ChangeEvent | None:
        """The deploy that put this commit live: of a service it changes where that is known,
        otherwise the first to carry it."""
        deploys = self.carried.get(commit.sha, [])
        own = [d for d in deploys if d.service in commit.services]
        return (own or deploys or [None])[0]

    def is_waiting(self, commit: CommitCandidate) -> bool:
        """Merged, but not live anywhere it matters. Only said when every service the commit
        changes has deploys on record; a missing record is not evidence."""
        if commit.sha in self.carried:
            return False
        services = commit.services or list(self.waiting)
        return bool(services) and all(commit.sha in self.waiting.get(s, ()) for s in services)


def shipping(repo: GitRepo, deploys: list[ChangeEvent], onset: datetime) -> Shipping:
    """Read what each deploy before `onset` carried. Never raises: a deploy of a commit this
    clone does not have is skipped."""
    out = Shipping()
    by_service: dict[str, list[ChangeEvent]] = {}
    for d in sorted(deploys, key=lambda d: d.at):
        if d.sha and d.at <= onset and d.kind in ("deploy", "rollback"):
            by_service.setdefault(d.service, []).append(d)
    for service, history in by_service.items():
        previous, live = "", ""
        for d in history:
            start = d.previous_sha or previous
            try:
                sha = repo._run("rev-parse", "--verify", "--quiet", f"{d.sha}^{{commit}}").strip()
                repo._require_visible(sha)
                spec = [sha, f"^{start}"] if start else [sha, "-1"]
                carried = repo._run("rev-list", f"--max-count={MAX_CARRIED}", *spec).split()
            except GitError as exc:
                log.info("cannot place deploy %s: %s", d.id, exc)
                continue
            for c in carried:
                out.carried.setdefault(c, []).append(d)
            previous = live = sha
        if live:
            try:
                out.waiting[service] = frozenset(
                    repo._run("rev-list", "--max-count=2000", repo.ref, f"^{live}").split())
            except GitError:
                pass
    return out


def date_by_deploy(repo: GitRepo, commits: list[CommitCandidate], ship: Shipping, topology: dict,
                   since: datetime) -> list[CommitCandidate]:
    """The commits that were live, each dated by its deploy: those given, less any still waiting,
    plus older ones that a deploy since `since` carried in."""
    known = {c.sha for c in commits}
    late = [sha for sha, deploys in ship.carried.items()
            if sha not in known and any(d.at >= since for d in deploys)]
    pool = commits + (repo.describe(late) if late else [])
    out = []
    for c in pool:
        c.services = services_for_files(c.files, topology)
        if ship.is_waiting(c):
            continue
        d = ship.deploy_of(c)
        if d is not None:
            c.landed_at = d.at
            c.deploy_id = d.id
        out.append(c)
    return out
