"""Verdicts have to be earned: enough read, the whole window searched, and a second reader who agrees."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eval"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eval" / "realworld"))

import build as realworld  # noqa: E402
import checked  # noqa: E402
import run_eval  # noqa: E402
from incidentpilot.agent import SYSTEM_PROMPT, TOOLS, DiagnosisAgent, ToolContext, dispatch  # noqa: E402
from incidentpilot.agent.loop import CHECKED_PROMPT, SECOND_READER_PROMPT  # noqa: E402
from incidentpilot.gitctx import GitRepo  # noqa: E402
from incidentpilot.models import Alert  # noqa: E402

ONSET = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
ALERT = Alert(fingerprint="f", source="generic", service="shop", severity="sev2", started_at=ONSET,
              title="Checkout panics on arm64", description="index out of range in roundUp(x[0])")


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    """Fourteen commits, one an hour, and one more after the alert."""
    path = tmp_path_factory.mktemp("window")

    def git(*args, when=ONSET):
        env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_DATE": when.isoformat(),
               "GIT_COMMITTER_DATE": when.isoformat()}
        return subprocess.run(["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@e.x", "-c",
                               "commit.gpgsign=false", "-c", "core.hooksPath=", *args], check=True, env=env,
                              capture_output=True, text=True).stdout.strip()

    git("init", "-q", "-b", "main")
    for i in range(15):
        (path / f"part{i}.go").write_text(f"var v{i} = roundUp(x[0])\n" if i == 3 else f"var v{i} = {i}\n")
        (path / "shared.go").write_text(f"var all = {i}\n")
        git("add", ".")
        git("commit", "-q", "-m", f"tune part {i}", when=ONSET + timedelta(hours=i - 13.5 if i < 14 else 3))
    shas = git("log", "--reverse", "--format=%H").split()
    return SimpleNamespace(past=GitRepo(path).at(ONSET), shas=shas)


@pytest.fixture
def ctx(repo) -> ToolContext:
    window = {c.sha: c for c in repo.past.commits_in_window(ALERT, 72)}
    return ToolContext(alert=ALERT, repo=repo.past, index=None, topology={}, lookback_hours=72, keywords=[],
                       candidates=[window[s] for s in repo.shas[5:11]], considered=14)


class Client:
    """Plays a script, one entry per request: tool calls, or an exception to raise."""

    def __init__(self, *script):
        self.script, self.calls = list(script), []
        self.messages = SimpleNamespace(stream=self._stream)

    def _stream(self, **kwargs):
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        turn = self.script.pop(0)
        if isinstance(turn, Exception):
            raise turn
        response = SimpleNamespace(stop_reason="tool_use" if turn else "end_turn", stop_details=None, content=[
            SimpleNamespace(type="tool_use", name=n, input=a, id=f"t{i}") for i, (n, a) in enumerate(turn)],
            usage=SimpleNamespace(input_tokens=10, output_tokens=1, cache_creation_input_tokens=0,
                                  cache_read_input_tokens=5 if len(self.calls) > 1 and "cache_control" in kwargs else 0))
        return _Open(response)


class _Open:
    def __init__(self, response):
        self.get_final_message = lambda: response

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def read(*shas):
    return [("get_commit_diff", {"sha": s[:10]}) for s in shas]


def submit(sha="", confidence=0.9, needs_human=False):
    return [("submit_diagnosis", {"root_cause": "r", "offending_sha": sha[:10], "confidence": confidence, "reasoning": "It panics.",
                                  "evidence": [], "ruled_out": [], "runbook_ids": [], "remediation": [],
                                  "rollback_command": "", "needs_human": needs_human})]


def second(sha="", why="the index"):
    return [("record_reading", {"commit": sha[:10], "why": why})]


def run(ctx, *script, **settings):
    client = Client(*script)
    agent = DiagnosisAgent(model="claude-sonnet-5", client=client, **{"check_verdicts": True, **settings})
    verdict, transcript, usage = agent.run(ctx, [], {}, {})
    assert not client.script, "the agent stopped before the script did"
    return verdict, client, transcript, usage


# ------------------------------------------------------------------------- the agent


def test_a_verdict_resting_on_one_diff_is_handed_back(ctx, repo):
    guilty, rest = repo.shas[5], repo.shas[6:10]
    verdict, client, transcript, usage = run(ctx, read(guilty), submit(guilty), read(*rest), submit(guilty), second(guilty))
    back = client.calls[2]["messages"][-1]["content"][0]
    assert back["is_error"] and "read 1 of" in back["content"] and all(s[:10] in back["content"] for s in rest)
    assert (verdict.offending_sha, verdict.confidence, verdict.needs_human) == (guilty[:10], 0.9, False)
    assert verdict.reasoning == "It panics."                    # agreement adds nothing
    assert transcript[-1].name == "second_reading" and usage["requests"] == 5 and "uncached_followups" not in usage


def test_the_second_reader_is_told_nothing_about_the_first(ctx, repo):
    guilty = repo.shas[9]
    _, client, _, _ = run(ctx, read(*repo.shas[5:10]), submit(guilty), second(guilty))
    asked = client.calls[-1]
    text = asked["messages"][0]["content"]
    assert len(asked["messages"]) == 1 and asked["system"][0]["text"] == SECOND_READER_PROMPT
    assert "It panics." not in text and "score" not in text and "why ranked" not in text
    assert ALERT.title in text and ALERT.description in text
    order = [text.index(f"### {s[:10]}") for s in sorted(repo.shas[5:10])]
    assert order == sorted(order)
    assert "cache_control" not in asked and "cache_control" not in asked["system"][0]
    assert [t["name"] for t in asked["tools"]] == ["record_reading"]


@pytest.mark.parametrize("reading, said", [
    (lambda shas: second(shas[7], "it is that one"), "it is that one"), (lambda shas: second(""), "found no commit"),
    (lambda shas: second("f" * 40), "ffffffffff"), (lambda shas: [], "nobody has confirmed"),
    (lambda shas: RuntimeError("overloaded"), "nobody has confirmed")])
def test_without_agreement_the_verdict_is_only_a_lead(ctx, repo, reading, said):
    guilty = repo.shas[5]
    verdict, *_ = run(ctx, read(*repo.shas[5:10]), submit(guilty), reading(repo.shas))
    assert verdict.offending_sha == guilty[:10] and verdict.needs_human and verdict.confidence == 0.5
    assert said in verdict.reasoning


def test_giving_up_takes_a_look_at_the_rest_of_the_window(ctx, repo):
    five = read(*repo.shas[5:10])
    for unsure in (submit("", 0.3, True), submit(repo.shas[5], 0.4, True)):
        verdict, client, transcript, _ = run(ctx, five, unsure, [("search_commits", {"text": "roundUp(x[0])"})], unsure)
        assert "8 commits in the window" in client.calls[2]["messages"][-1]["content"][0]["content"]
        assert repo.shas[3][:10] in client.calls[3]["messages"][-1]["content"][0]["content"]
        assert verdict.needs_human and transcript[-1].name == "submit_diagnosis"      # already flagged: no second reading
    ctx.considered = len(ctx.candidates)                        # nothing beyond the shortlist to look at
    run(ctx, five, submit("", 0.3, True))


def test_a_confident_no_commit_is_read_again_too(ctx, repo):
    look = [*read(*repo.shas[5:10]), ("search_commits", {})]
    agreed, *_ = run(ctx, look, submit("", 0.9), second(""))
    assert not agreed.needs_human and agreed.confidence == 0.9
    disputed, *_ = run(ctx, look, submit("", 0.9), second(repo.shas[6]))
    assert disputed.needs_human and repo.shas[6][:10] in disputed.reasoning


def test_a_verdict_that_never_passes_goes_out_flagged(ctx, repo):
    verdict, client, _, _ = run(ctx, *[submit(repo.shas[5])] * 3)
    assert verdict.needs_human and verdict.confidence == 0.5 and "without having read its diff" in verdict.reasoning
    assert len(client.calls) == 3


def test_a_diff_that_could_not_be_read_does_not_count(ctx, repo):
    _, client, _, _ = run(ctx, read(*repo.shas[5:9], repo.shas[14]), submit(repo.shas[5]),
                          read(repo.shas[9]), submit(repo.shas[5]), second(repo.shas[5]))
    assert "read 4 of" in client.calls[2]["messages"][-1]["content"][0]["content"]


def test_the_published_agent_is_unchanged(ctx, repo):
    verdict, client, _, _ = run(ctx, submit(repo.shas[5]), check_verdicts=False)
    assert not verdict.needs_human and verdict.confidence == 0.9
    first = client.calls[0]
    assert first["tools"] is TOOLS and first["system"][0]["text"] == SYSTEM_PROMPT
    assert "not listed here" not in first["messages"][0]["content"]
    _, client, _, _ = run(ctx, *[submit(repo.shas[5])] * 3)
    first = client.calls[0]
    assert first["system"][0]["text"] == CHECKED_PROMPT and "8 more commits landed" in first["messages"][0]["content"]
    assert first["tools"][-1]["name"] == "submit_diagnosis" and "search_commits" in [t["name"] for t in first["tools"]]
    assert "2026" not in CHECKED_PROMPT + SECOND_READER_PROMPT and "{" not in CHECKED_PROMPT + SECOND_READER_PROMPT


# ------------------------------------------------------------------------ searching


def test_search_covers_messages_files_and_changed_lines(ctx, repo):
    def found(**args):
        out = dispatch("search_commits", args, ctx)
        return {i for i, sha in enumerate(repo.shas) if sha[:10] in out}

    assert found(text="ROUNDUP(X[0])") == {3}                   # literal, any case, only in the diff
    assert found(text="tune part 12") == {12}
    assert found(path="part7") == {7}
    assert found(text="tune", path="part7.go") == {7}
    assert found() == set(range(14))                            # and never the one after the alert
    assert "None of the 14" in dispatch("search_commits", {"text": "a.*b"}, ctx)
    assert dispatch("search_commits", {}, ctx).count("\n* ") == len(ctx.candidates)


def test_one_file_of_a_large_commit_can_be_read(ctx, repo):
    out = dispatch("get_commit_diff", {"sha": repo.shas[4], "path": "part4.go"}, ctx)
    assert "part4.go" in out and "shared.go" not in out
    assert "shared.go" in dispatch("get_commit_diff", {"sha": repo.shas[4]}, ctx)


# ----------------------------------------------------------------------- the decision


def row(i, right, flagged=False, rank=1, **more):
    return {"incident_id": f"I{i}", "correct": right, "needs_human": flagged, "truth_rank": rank, "source": "agent",
            "negative": False, "verdict_sha": "a", **more}


def test_the_rule_asks_for_safer_and_no_worse():
    old = [row(0, True), row(1, True), *(row(i, False) for i in range(2, 6)), *(row(i, False, True) for i in range(6, 20))]
    halved = [*old[:2], row(2, False, True), row(3, False, True), *old[4:]]
    assert checked.judge(old, halved)[0]
    assert not checked.judge(old, old)[0]                                       # no safer
    assert checked.judge(old, [row(0, False, True), *halved[1:]])[0]            # one lost is within reach of luck
    assert not checked.judge(old, [row(0, False, True), row(1, False, True), *halved[2:]])[0]
    timid = [row(i, i < 5, True) for i in range(20)]
    assert not checked.judge([row(i, i < 5) for i in range(20)], timid)[0]      # flagging everything is not an answer
    broken, why = checked.judge(old, [{**halved[0], "source": "heuristic"}, *halved[1:]])
    assert not broken and "I0" in why[0]
    with pytest.raises(ValueError):
        checked.judge(old, halved[1:])


def test_the_rule_for_negatives():
    clean = [row(i, True, negative=True, verdict_sha=None) for i in range(8)]
    one_flagged = [row(0, False, True, negative=True), *clean[1:]]
    assert checked.judge(clean, clean)[0] and checked.judge(clean, one_flagged)[0]
    assert not checked.judge(clean, [row(0, False, negative=True), *clean[1:]])[0]
    assert checked.by_chance(5, 0) == pytest.approx(1 / 16) and checked.by_chance(0, 0) == 1.0


def test_an_interrupted_run_is_picked_up_but_not_by_other_code(tmp_path, monkeypatch):
    monkeypatch.setattr(run_eval, "RESULTS_DIR", tmp_path)
    monkeypatch.setattr(run_eval, "_pilot_factory", lambda config: lambda record: SimpleNamespace(
        index=SimpleNamespace(size=1, embedder=SimpleNamespace(name="e"))))
    asked = []

    def score(record, pilot, use_agent):
        asked.append(record["incident_id"])
        if len(asked) == 3:
            raise KeyboardInterrupt
        return row(record["incident_id"], True, confidence=0.9, usage={}, tool_calls=1, seconds=1.0) | {
            "incident_id": record["incident_id"]}

    monkeypatch.setattr(run_eval, "score_one", score)
    records = [{"incident_id": f"A{i}"} for i in range(4)]
    config = run_eval.load_config()
    with pytest.raises(KeyboardInterrupt):
        run_eval.run_suite("fresh", records, ["agent"], config, quiet=True)
    asked.clear(), asked.extend("xxx")
    report = run_eval.run_suite("fresh", records, ["agent"], config, quiet=True, jobs=2)
    assert sorted(asked[3:]) == ["A2", "A3"] or sorted(asked[3:]) == ["A2"]     # the pool may have got to A3 already
    assert [r["incident_id"] for r in report["rows"]["agent"]] == ["A0", "A1", "A2", "A3"]
    assert not list(tmp_path.glob("unfinished*"))


# ------------------------------------------------------------------ the fresh incidents


def test_sentences_that_scrubbing_cut_off_are_dropped():
    assert realworld.tidy("The benchmark is failing on arm64. Likely due to .") == "The benchmark is failing on arm64."
    assert realworld.tidy("It crashes in\nthe linker on windows builds") == "It crashes in\nthe linker on windows builds"
    assert realworld.tidy("aka\nThe builders time out, starting with") == ""
    assert realworld.headline("Seen on the dashboard today\nThe race builder fails") == "The race builder fails"


def test_a_change_undone_together_with_another_is_not_a_question():
    truth, other = "a" * 40, "b" * 40
    record = {"revert_sha": "r1", "ground_truth_sha": truth, "ground_truth_subject": "make it fast"}

    def undone(minutes=1, who="Ann", what=other):
        return [("r1", ONSET, "Ann", truth), ("r2", ONSET + timedelta(minutes=minutes), who, what)]

    assert realworld.has_companion(record, undone())
    assert realworld.has_companion(record, undone(what="regenerate files"))
    assert not realworld.has_companion(record, undone(minutes=90))
    assert not realworld.has_companion(record, undone(who="Bo"))
    assert not realworld.has_companion(record, undone(what=truth[:10]))         # the same change, undone twice
    assert not realworld.has_companion(record, undone(what="make it fast"))
