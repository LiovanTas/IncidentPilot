"""The adaptive ranker: evidence weighed by the incident and the repository, never the future."""

from __future__ import annotations

import os
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from incidentpilot import ranking
from incidentpilot.gitctx import GitRepo, _parse_log, _renamed_to
from incidentpilot.history import HistoryCommit, RepoProfile, load_history, undone_by
from incidentpilot.models import Alert, CommitCandidate
from incidentpilot.ranking import (
    FEATURES,
    onset_certainty,
    rank,
    rank_window,
    shipped_weights,
    shortlist,
    terms,
)

ONSET = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)
TOPOLOGY = {"shared_paths": ["libs/"], "services": {
    "api": {"paths": ["services/api/"], "depends_on": ["db"]},
    "db": {"paths": ["services/db/"], "depends_on": []},
    "ads": {"paths": ["services/ads/"], "depends_on": []}}}


def alert(text="goavro decode panics", service="api", metrics=None, **labels) -> Alert:
    return Alert(fingerprint="f", source="t", service=service, severity="sev2", title=text,
                 started_at=ONSET, metrics=metrics or {}, labels=labels)


def commit(name: str, subject="tidy up", files=("services/ads/x.py",), hours=5.0, body="") -> CommitCandidate:
    when = ONSET - hours * HOUR
    return CommitCandidate(sha=(name * 40)[:40], author="a", authored_at=when, landed_at=when,
                           subject=subject, body=body, files=list(files))


def ranked(a: Alert, commits, topology=None, profile=None):
    out, none = rank(a, commits, topology or {}, profile or RepoProfile(), shipped_weights())
    return out, none


# ----------------------------------------------------------------------- words


def test_identifiers_are_split_and_words_reduced_to_a_stem():
    found = terms("DB_POOL_SIZE queuePool timeouts HTTPServer caching the")
    assert {"pool", "size", "queu", "timeout", "http", "server", "cach"} <= found
    assert "the" not in found
    assert terms("cache") == terms("caching") - {"caching"}


def test_a_rare_shared_word_beats_a_common_one():
    crowd = [commit(str(i), subject="fix panics in handler") for i in range(9)]
    culprit = commit("a", subject="bump goavro")
    out, _ = ranked(alert("panics after goavro update"), [*crowd, culprit])
    assert out[0] is culprit
    assert "goavro (in 1 of 10)" in " ".join(culprit.rationale)


def test_the_repositorys_own_name_is_not_evidence():
    assert "grafana" not in ranking.alert_terms(alert("grafana panels broken", service="grafana", repo="grafana"))


# ---------------------------------------------------------------------- timing


def test_timing_counts_for_as_much_as_the_onset_is_known():
    assert onset_certainty(alert()) == 0.0
    assert onset_certainty(alert(metrics={"duration_minutes": 9})) == 0.0
    assert onset_certainty(alert(metrics={"error_rate_after": 0.2})) == 1.0
    assert onset_certainty(alert(metrics={"onset_range_minutes": 0})) == 1.0
    assert 0.4 < onset_certainty(alert(metrics={"onset_range_minutes": 120})) < 0.6

    def gap(metrics):
        fresh, old = commit("a", hours=0.5), commit("b", hours=40)
        ranked(alert("x", metrics=metrics), [fresh, old])
        return fresh.score / old.score

    assert gap({"error_rate_after": 0.2}) > 3 * gap({}) > 3


def test_a_commit_after_the_onset_is_never_a_suspect():
    late = commit("a", subject="goavro", hours=-2)
    out, _ = ranked(alert(), [late, commit("b")])
    assert late.score == 0.0 and out[-1] is late and "after the alert fired" in late.rationale[0]
    # A detector's onset is precise, so there is less slack for clocks than with a reported one.
    slightly = commit("c", hours=-0.4)
    ranked(alert(), [slightly])
    assert slightly.score > 0
    ranked(alert(metrics={"onset_range_minutes": 2}), [slightly])
    assert slightly.score == 0.0


def test_lags_learned_from_this_repository_shift_suspicion():
    slow_to_notice = RepoProfile(commits=500, bad=60, lags_h=[48.0] * 60)
    commits = [commit("a", hours=3), commit("b", hours=48)]
    ranked(alert("x"), commits)
    before = commits[0].score / commits[1].score
    by_sha = {c.sha[0]: c for c in commits}
    ranked(alert("x"), commits, profile=slow_to_notice)
    assert by_sha["b"].score / by_sha["a"].score > 1 / before


# ------------------------------------------------------------- reach and "none"


def test_probabilities_add_up_and_respond_to_the_evidence():
    metrics = {"error_rate_after": 0.2}
    out, none = ranked(alert("x", metrics=metrics),
                       [commit("a", files=["services/api/m.py"], hours=0.5), commit("b"), commit("c")], TOPOLOGY)
    assert sum(c.score for c in out) + none == pytest.approx(1.0, abs=0.01)
    assert out[0].sha.startswith("a") and out[0].score > none

    _, nothing_fits = ranked(alert("x", metrics=metrics),
                             [commit("a", hours=60), commit("b", hours=65), commit("c", hours=70)], TOPOLOGY)
    assert nothing_fits > 0.5 > none
    assert ranked(alert(), [])[1] == 1.0


def test_a_missing_service_map_silences_that_signal_instead_of_zeroing_it():
    out, none = ranked(alert(service="unknown"), [commit("a"), commit("b", subject="goavro")], TOPOLOGY)
    assert out[0].sha.startswith("b") and none < 0.5
    assert not any("known to use" in r for c in out for r in c.rationale)


def test_documentation_is_not_a_suspect_unless_the_alert_is_about_it():
    docs, code = commit("a", files=["AUTHORS", "docs/x.md"]), commit("b", files=["pkg/x.go"])
    assert ranked(alert("x"), [docs, code])[0][0] is code
    rows, _ = ranking.commit_features(alert("flaky tests"), [docs], RepoProfile(), (1.0,))
    assert rows[0]["inert"] == 0.0


def test_the_shortlist_grows_with_uncertainty():
    def scored(*scores):
        out = [commit(chr(97 + i)) for i in range(len(scores))]
        for c, s in zip(out, scores):
            c.score = s
        return out

    assert len(shortlist(scored(0.9, *[0.001] * 15), 12)) == 5
    assert len(shortlist(scored(*[0.05] * 16), 12)) == 12


def test_shipped_weights_make_sense():
    weights = shipped_weights()
    assert set(weights.weights) == set(FEATURES)
    assert weights.weights["words"] > 0 and weights.weights["timing"] > 0 > weights.weights["inert"]
    assert len(weights.lag_prior_h) >= 20


# --------------------------------------------------------------------- history


def past(name, hours_ago, subject="work", body="", files=("pkg/a/x.go",)) -> HistoryCommit:
    when = ONSET - hours_ago * HOUR
    return HistoryCommit(sha=(name * 40)[:40], parents=(), committed_at=when, landed_at=when,
                         subject=subject, body=body, files=list(files))


def test_reverts_teach_which_areas_break_and_how_fast_it_is_noticed():
    log = [past("a", 100, files=["pkg/bad/x.go"]),
           past("b", 90, 'Revert "work"', f"This reverts commit {'a' * 40}.", ["pkg/bad/x.go"])]
    log += [past(f"{i:02x}", 80 - i, files=["pkg/good/y.go"]) for i in range(40)]
    assert [(t.sha[0], u.sha[0]) for t, u in undone_by(log)] == [("a", "b")]
    profile = RepoProfile.learn(log)
    assert (profile.bad, profile.lags_h) == (1, [10.0])
    assert profile.area_risk(["pkg/bad/z.go"])[0] > 0 > profile.area_risk(["pkg/good/z.go"])[0]
    assert RepoProfile().area_risk(["pkg/bad/z.go"]) == (0.0, "")


def test_a_responders_confirmation_counts_like_a_revert():
    log = [past("a", 100, files=["pkg/bad/x.go"])] + [past(f"{i:02x}", 80 - i) for i in range(30)]
    assert RepoProfile.learn(log).bad == 0
    assert RepoProfile.learn(log, extra_bad={"a" * 40}).area_risk(["pkg/bad/z.go"])[0] > 0


@pytest.fixture
def repo(tmp_path):
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e.x",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e.x"}

    def git(*args, when=None):
        stamp = {"GIT_AUTHOR_DATE": when.isoformat(), "GIT_COMMITTER_DATE": when.isoformat()} if when else {}
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "commit.gpgsign=false", "-c",
                               "core.hooksPath=", *args], capture_output=True, text=True, check=True,
                              env={**env, **stamp}).stdout.strip()

    git("init", "-q", "-b", "main")
    shas = {}
    for name, hours, message in (("old", 200, "old work"), ("bad", 100, "swap goavro codec\n\nlonger\nbody"),
                                 ("undo", 90, None), ("late", -5, "after the alert")):
        (tmp_path / f"{name}.py").write_text(name, encoding="utf-8")
        git("add", ".")
        body = message or f'Revert "swap goavro codec"\n\nThis reverts commit {shas["bad"]}.'
        git("commit", "-q", "-m", body, when=ONSET - hours * HOUR)
        shas[name] = git("rev-parse", "HEAD")
    return tmp_path, shas


def test_history_stops_at_the_onset(repo):
    path, shas = repo
    view = GitRepo(path).at(ONSET)
    seen = {c.sha for c in load_history(view)}
    assert shas["undo"] in seen and shas["late"] not in seen
    before_the_revert = load_history(GitRepo(path).at(ONSET - 95 * HOUR))
    assert RepoProfile.learn(before_the_revert).bad == 0        # not known to be bad yet
    assert RepoProfile.learn(load_history(view)).bad == 1


def test_a_nearly_empty_window_is_widened(repo):
    path, shas = repo
    out = rank_window(GitRepo(path).at(ONSET), alert(), {}, lookback_hours=24, limit=12)
    assert out.lookback_hours == 336.0
    assert {c.sha for c in out.candidates} == {shas["old"], shas["bad"], shas["undo"]}
    assert out.basis["history_undone"] == 1


# --------------------------------------------------------------------- parsing


def test_multi_line_bodies_and_renames_survive_parsing():
    raw = ("\x1e" + "a" * 40 + "\x1fme\x1f2026-03-10T12:00:00+00:00\x1fsubject\x1fline one\n\nline two\x1f\n\n"
           "3\t1\tsrc/{old => new}/x.go\n-\t-\tlogo.png\n")
    parsed = _parse_log(raw)[0]
    assert parsed.body == "line one\n\nline two"
    assert parsed.files == ["src/new/x.go", "logo.png"] and parsed.churn == 4
    assert _renamed_to("a/{ => b}/c.go") == "a/b/c.go" and _renamed_to("old.go => new.go") == "new.go"


def test_the_weights_are_fitted_on_the_same_timing_the_ranker_uses():
    np = pytest.importorskip("numpy")
    import sys
    from pathlib import Path

    from incidentpilot import history
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eval"))
    import fit_ranker

    hours, own, prior = [0.2, 5.0, 30.0, 200.0], [10.0, 12.0, 60.0], [3.0, 20.0, 50.0]
    example = fit_ranker.Example(
        repo="r", sha="", kind="revert", has_reason=False, truth=0, static_rank=None,
        features=np.zeros((4, len(FEATURES))), hours=np.array(hours), lag_count=len(own),
        own_lag=np.array([history.lag_density(h, own) for h in hours]))
    fitted = fit_ranker.design(example, prior)[:, FEATURES.index("timing")]
    live = [ranking._timing(h, 0.0, RepoProfile(lags_h=own), tuple(prior)) for h in hours]
    assert fitted == pytest.approx(live)
