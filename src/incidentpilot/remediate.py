"""Undoing a change, once a person has said yes.

The only thing this program can do to anybody's system is open a pull request that reverts a commit.
It never merges, deploys or touches the main branch, and it does nothing without an approval that
names this exact proposal, so agreeing to one verdict cannot carry out a later, different one.

Off unless INCIDENTPILOT_OPEN_PRS is set. The model has no way to call any of this.
"""

from __future__ import annotations

import hashlib
import logging
import re
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from .gitctx import GitError, GitRepo
from .incidents import Incident
from .redact import redact

log = logging.getLogger("incidentpilot.remediate")

API = "https://api.github.com"
_SLUG = re.compile(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?$")


class CannotRemediate(RuntimeError):
    """Why nothing was done. The message is for the person who asked."""


@dataclass(frozen=True)
class Proposal:
    id: str
    incident_id: str
    sha: str
    title: str
    branch: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self) | {"does": f"Opens a pull request reverting {self.sha[:10]}. Does not merge it."}


def propose(incident: Incident, repo: GitRepo) -> Proposal | None:
    """What could be undone for this incident: the commit it is blamed on, if there is one."""
    feedback = incident.feedback or {}
    if feedback.get("verdict") == "false_alarm":
        return None
    sha = feedback.get("sha") or ((incident.verdict or {}).get("offending_sha") if feedback.get("verdict") != "wrong" else None)
    if not sha:
        return None
    try:
        full = repo._run("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}").strip()
        subject = repo._run("show", "-s", "--format=%s", full).strip()
    except GitError:
        return None
    key = hashlib.sha256(f"{incident.id}|{full}".encode()).hexdigest()[:12]
    return Proposal(key, incident.id, full, f'Revert "{subject}"'[:200], f"incidentpilot/revert-{full[:10]}")


def _git(folder: Path, *args: str) -> str:
    try:
        done = subprocess.run(["git", "-C", str(folder), "-c", "core.hooksPath=", "-c", "commit.gpgsign=false", *args],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
    except subprocess.TimeoutExpired as exc:
        raise CannotRemediate(f"git {args[0]} took longer than three minutes") from exc
    if done.returncode:
        # Git quotes the remote's address, which can have a login in it.
        raise CannotRemediate(f"git {args[0]} failed: {redact((done.stderr or done.stdout).strip())[:400]}")
    return done.stdout


def open_revert(proposal: Proposal, incident: Incident, repo: Path, base: str, approved_by: str, token: str,
                identity: tuple[str, str], remote: str = "origin",
                post: Callable[..., Any] | None = None) -> str:
    """Revert on a new branch, in a scratch checkout, and open a pull request. Returns its link."""
    address = _git(repo, "remote", "get-url", "--push", remote).strip()
    slug = _SLUG.search(address)
    if not slug:
        raise CannotRemediate(f"the {remote} remote is not on GitHub")
    _git(repo, "fetch", "--quiet", remote, base)
    start = _git(repo, "rev-parse", "FETCH_HEAD").strip()
    if subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", proposal.sha, start],
                      capture_output=True).returncode:
        raise CannotRemediate(f"{proposal.sha[:10]} is not on {base}, so there is nothing to revert there")

    with tempfile.TemporaryDirectory(prefix="incidentpilot-") as scratch:
        tree = Path(scratch) / "tree"
        _git(repo, "worktree", "add", "--quiet", "--detach", str(tree), start)
        try:
            merge = len(_git(tree, "rev-list", "--parents", "-1", proposal.sha).split()) > 2
            try:
                _git(tree, "-c", f"user.name={identity[0]}", "-c", f"user.email={identity[1]}", "revert",
                     "--no-edit", *(["-m", "1"] if merge else []), proposal.sha)
            except CannotRemediate as exc:
                raise CannotRemediate(f"{proposal.sha[:10]} does not revert cleanly on {base}; "
                                      f"it needs a person. {exc}") from exc
            # Refused if the branch exists, which means somebody has already done this.
            _git(tree, "push", "--quiet", remote, f"HEAD:refs/heads/{proposal.branch}")
        finally:
            subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(tree)], capture_output=True)

    try:
        response = (post or _http)(f"{API}/repos/{slug[1]}/pulls", token, {
            "title": proposal.title, "head": proposal.branch, "base": base,
            "body": _body(proposal, incident, approved_by)})
    except Exception as exc:
        # It may have been opened before the answer was lost, so the branch is left alone.
        raise CannotRemediate(f"pushed {proposal.branch}, but got no answer from GitHub ({type(exc).__name__}). "
                              "Open the pull request by hand if it is not there") from exc
    if response.status_code != 201:
        _git(repo, "push", "--quiet", remote, "--delete", proposal.branch)      # so it can be tried again
        raise CannotRemediate(f"GitHub refused the pull request (HTTP {response.status_code}); nothing was left behind")
    return str(response.json()["html_url"])


def _body(proposal: Proposal, incident: Incident, approved_by: str) -> str:
    verdict = incident.verdict or {}
    return "\n".join([
        f"Reverts {proposal.sha}.", "",
        f"Incident {incident.id}: {incident.title}", "",
        f"Suspected cause ({verdict.get('confidence', 0):.0%} confident): {verdict.get('root_cause', 'not recorded')}", "",
        f"Opened by IncidentPilot after {approved_by} approved it. Review and merge it like any other change."])


def _http(url: str, token: str, body: dict) -> Any:
    import httpx

    return httpx.post(url, json=body, timeout=30.0, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28"})
