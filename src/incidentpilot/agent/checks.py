"""What a verdict has to have done before it is believed, when the agent can only read commits.

On real reverts the agent was wrong in two ways: it settled on the first diff that looked plausible,
having read one or two, and it gave up or guessed without looking past its shortlist. Neither shows in
what it says about itself, so neither is left to it. Code can see what was read and what was searched:

  read enough     the accused commit, and at least five suspects in all
  looked wider    before saying nothing fits, or that it is unsure
  agreed on       a second reading of the same diffs, by a reader who is not told the first one's
                  answer or the ranking, lands on the same commit

The first two are handed back to be put right. The third only ever makes a verdict less sure.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..models import Diagnosis
from .tools import ToolContext

READ_AT_LEAST = 5
RESUBMITS = 2                   # times a verdict that fails its checks is handed back
UNSETTLED = 0.5                 # most confidence a verdict that failed a check may claim
READ_AGAIN = 8                  # diffs given to the second reader
DIFF_CHARS = 12_000             # of one commit, for the second reader

_SHOWN = re.compile(r"commit ([0-9a-f]{40})\b")


@dataclass
class Trail:
    """What an investigation has looked at."""

    diffs: dict[str, str] = field(default_factory=dict)     # full SHA -> what was shown of it
    searched: bool = False                                  # looked past the shortlist

    def saw(self, tool: str, args: dict[str, Any], output: str, listed: int) -> None:
        """Note one successful tool call. `listed` is how long the shortlist is."""
        if tool == "search_commits":
            self.searched = True
        elif tool == "list_commit_candidates":
            wider = int(args.get("limit") or 10) > listed or args.get("lookback_hours") or args.get("service")
            self.searched = self.searched or bool(wider)
        elif tool == "get_commit_diff" and (shown := _SHOWN.match(output)):
            before = self.diffs.get(shown.group(1), "")
            if output not in before:
                self.diffs[shown.group(1)] = f"{before}\n{output}".strip()

    def read(self, sha: str) -> str | None:
        """The full SHA of a commit whose diff was read, given any prefix of it."""
        sha = sha.strip().lower()
        return next((full for full in self.diffs if len(sha) >= 7 and full.startswith(sha)), None)


def problems(verdict: Diagnosis, trail: Trail, ctx: ToolContext) -> list[str]:
    """What the investigation behind a verdict skipped, in words the agent can act on."""
    out = []
    sha = verdict.offending_sha
    if sha and not trail.read(sha):
        out.append(f"you blame {sha[:10]} without having read its diff")
    enough = min(READ_AT_LEAST, len(ctx.candidates))
    if len(trail.diffs) < enough:
        unread = [c.short_sha for c in ctx.candidates if c.sha not in trail.diffs]
        out.append(f"you have read {len(trail.diffs)} of the suspects' diffs; read at least {enough} before "
                   f"deciding. Not read yet, likeliest first: {', '.join(unread[:8])}")
    beyond = (ctx.considered or 0) - len(ctx.candidates)
    if (not sha or verdict.needs_human) and beyond > 0 and not trail.searched:
        out.append(f"nothing you read settles it, and {beyond} commits in the window are not on your shortlist; "
                   "look through them with search_commits before giving up")
    return out


def unsettled(verdict: Diagnosis, why: str) -> Diagnosis:
    """The same verdict, as a lead for a person to check."""
    verdict.needs_human = True
    verdict.confidence = min(verdict.confidence, UNSETTLED)
    verdict.reasoning = f"{verdict.reasoning} ({why})".strip()
    return verdict


def to_read_again(verdict: Diagnosis, trail: Trail) -> dict[str, str]:
    """The diffs for the second reader: the accused, then the others in the order they were read."""
    accused = trail.read(verdict.offending_sha or "")
    order = [accused] if accused else []
    order += [sha for sha in trail.diffs if sha != accused]
    return {sha: trail.diffs[sha][:DIFF_CHARS] for sha in order[:READ_AGAIN]}


def compare(verdict: Diagnosis, reading: dict[str, Any] | None, trail: Trail) -> Diagnosis:
    """The verdict after a second reading: untouched if they agree, a lead if they do not."""
    if reading is None:
        return unsettled(verdict, "A second reading of the diffs could not be made, so nobody has confirmed this.")
    picked, why = str(reading.get("commit") or "").strip(), str(reading.get("why") or "").strip()
    accused = trail.read(verdict.offending_sha or "")
    if (trail.read(picked) if picked else None) == accused and bool(picked) == bool(accused):
        return verdict
    other = f"pointed at {picked[:10]} instead" if picked else "found no commit that explains it"
    return unsettled(verdict, f"A second reading of the same diffs, made without seeing this answer, {other}: {why}")
