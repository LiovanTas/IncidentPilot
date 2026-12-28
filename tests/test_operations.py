"""Running it: people, pages, memory, approvals, restarts, and what it says about itself."""

from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from incidentpilot import memory, postmortem, remediate, slack
from incidentpilot.detect import Watcher
from incidentpilot.gitctx import GitRepo
from incidentpilot.incidents import Desk
from incidentpilot.live import Loki, Responder
from incidentpilot.models import utcnow
from incidentpilot.paging import Pager
from incidentpilot.selfmetrics import SelfMetrics
from incidentpilot.store import Store
from incidentpilot.traces import Span
from test_incidents import GUILTY, MINUTE, T0, TOPOLOGY, Clock, FakePilot, alert
from test_server import TOKEN, client, firing, when_diagnosed  # noqa: F401  (client is a fixture)


class Service:
    """Stands in for PagerDuty, Slack or GitHub: keeps what it is sent."""

    def __init__(self, broken=False):
        self.sent, self.broken = [], broken

    def __call__(self, url, *args, json=None):
        self.sent.append(json or args[-1])
        if self.broken:
            raise OSError(f"cannot reach {url}")
        return SimpleNamespace(status_code=201, raise_for_status=lambda: None,
                               json=lambda: {"html_url": "https://github.com/acme/shop/pull/7"})


@pytest.fixture
def live(tmp_path):
    clock, pilot, pagerduty, said = Clock(), FakePilot(), Service(), []
    pilot.topology = TOPOLOGY
    store = Store(tmp_path / "t.db")

    def start():
        desk = Desk(tmp_path / "state.db", TOPOLOGY, clock)
        return Responder(pilot, desk, Watcher(TOPOLOGY), clock, store=store, pager=Pager("key", pagerduty),
                         escalate_after={"sev1": 10}, say=said.append)
    yield SimpleNamespace(clock=clock, pilot=pilot, pagerduty=pagerduty, said=said, store=store, start=start,
                          actions=lambda: [e["event_action"] for e in pagerduty.sent])
    store.close()


def feed(live, responder, first, last, rate):
    """Error rate and traffic for the ledger, a minute at a time, as the watch loop would."""
    for i in range(first, last):
        live.clock.now = T0 + i * MINUTE
        wobble = 1 + (i % 7) * 0.01
        responder.on_samples([("ledger", "error_rate", live.clock.now, rate * wobble),
                              ("ledger", "rps", live.clock.now, 20 * wobble)])
        responder.tick()


# ------------------------------------------------------------------ noticing and paging


def test_a_problem_it_finds_itself_pages_once_and_closes_the_page(live):
    responder = live.start()
    feed(live, responder, 0, 200, 0.0002)
    assert live.pagerduty.sent == []
    feed(live, responder, 200, 215, 0.3)
    assert live.actions() == ["trigger"] and live.pagerduty.sent[0]["payload"]["component"] == "ledger"
    incident = next(iter(responder.desk.incidents.values()))
    assert {a["source"] for a in incident.alerts.values()} == {"incidentpilot-watch", "incidentpilot-slo"}
    responder.acknowledge(incident.id, "ana")
    feed(live, responder, 215, 330, 0.0002)
    assert incident.status == "resolved" and live.actions() == ["trigger", "acknowledge", "resolve"]
    assert {e["dedup_key"] for e in live.pagerduty.sent} == {incident.id}


def test_an_alert_that_already_paged_somebody_does_not_page_again(live):
    responder = live.start()
    responder.on_payload(firing("cart-service"))
    assert responder.desk.incidents and live.pagerduty.sent == []


def test_pagerduty_being_down_changes_nothing_else(live, caplog):
    live.pagerduty.broken = True
    responder = live.start()
    feed(live, responder, 0, 200, 0.0002)
    feed(live, responder, 200, 210, 0.3)
    assert responder.desk.incidents and "routing_key" not in caplog.text and "key" not in \
        " ".join(r.getMessage().split("(")[-1] for r in caplog.records)


def report(live, responder, first, last, names):
    """Steady, healthy numbers from these services, a minute at a time."""
    for i in range(first, last):
        live.clock.now = T0 + i * MINUTE
        responder.on_samples([(n, "cpu", live.clock.now, 20 + i % 3) for n in names])
        responder.tick()


def test_who_calls_whom_is_learned_so_one_outage_is_one_incident(live):
    live.pilot.topology = {"services": {}}                      # nobody ever wrote a map
    responder = Responder(live.pilot, Desk(live.store.path + ".state", {}, live.clock), Watcher({}), live.clock, store=live.store)
    for i in range(10):
        start = T0.timestamp() + i
        responder.on_spans([Span(f"t{i}", "a", "", "web", "GET /", start, 30, False),
                            Span(f"t{i}", "b", "a", "cart", "GET /cart", start, 20, False)])
    live.store.finish_traces(force=True)
    for i in range(215):
        live.clock.now = T0 + i * MINUTE
        rate = 0.3 if i >= 200 else 0.002
        responder.on_samples([(s, "error_rate", live.clock.now, rate * (1 + i % 7 * 0.01)) for s in ("web", "cart")])
        responder.tick()
    [incident] = responder.desk.incidents.values()
    assert incident.service == "cart" and set(incident.services) == {"web", "cart"}


def test_a_sender_with_a_fast_clock_does_not_blind_the_detector(live, caplog):
    responder = live.start()
    feed(live, responder, 0, 200, 0.0002)
    ahead = live.clock.now + timedelta(hours=3)
    responder.on_samples([("ledger", "error_rate", ahead, 0.0)])
    responder.on_spans([Span("t", "a", "", "ledger", "GET", ahead.timestamp(), 1, False)])
    assert responder.on_logs([("ledger", ahead.timestamp(), "hello", None, "")]) == 0
    assert caplog.text.count("its clock is wrong") == 1
    feed(live, responder, 200, 215, 0.3)
    assert len(responder.desk.incidents) == 1


def test_a_service_that_goes_quiet_is_a_problem_until_it_is_heard_from(live):
    responder = live.start()
    report(live, responder, 0, 60, ["a", "b", "c"])
    assert not responder.desk.incidents
    report(live, responder, 60, 70, ["a", "b"])
    [incident] = responder.desk.incidents.values()
    assert incident.service == "c" and live.actions() == ["trigger"]
    assert incident.started_at == (T0 + 60 * MINUTE).isoformat()

    responder = live.start()                        # it is still our problem after a restart
    responder.learn()
    report(live, responder, 70, 80, ["a", "b"])
    assert len(responder.desk.incidents) == 1 and live.actions() == ["trigger"]
    report(live, responder, 80, 82, ["a", "b", "c"])
    assert responder.desk.incidents[incident.id].status == "resolved" and live.actions() == ["trigger", "resolve"]


def test_everything_going_quiet_is_the_collector_and_not_an_outage(live, caplog):
    responder = live.start()
    report(live, responder, 0, 60, ["a", "b", "c"])
    report(live, responder, 60, 75, ["a"])
    assert not responder.desk.incidents and "is telemetry still arriving" in caplog.text


def test_a_restart_in_the_middle_of_an_outage_keeps_the_incident(live):
    before = live.start()
    feed(live, before, 0, 200, 0.0002)
    feed(live, before, 200, 215, 0.3)
    [incident_id] = before.desk.incidents
    after = live.start()
    after.learn()
    feed(live, after, 215, 220, 0.3)
    assert list(after.desk.incidents) == [incident_id] and live.actions() == ["trigger"]
    feed(live, after, 220, 340, 0.0002)
    assert after.desk.incidents[incident_id].status == "resolved" and live.actions() == ["trigger", "resolve"]


def test_reminders_double_their_wait_and_stop(live):
    responder = live.start()
    responder.desk.receive(alert(severity="sev1"))
    responder.desk.receive(alert("search-api", severity="sev2"))        # no limit set for sev2
    sent = []
    for minute in range(200):
        live.clock.now = T0 + minute * MINUTE
        if responder.escalate_due():
            sent.append(minute)
    assert sent == [10, 30, 70] and len(live.said) == 3 and "checkout-api" in live.said[0]


def test_acknowledging_stops_reminders(live):
    responder = live.start()
    incident, _ = responder.desk.receive(alert(severity="sev1"))
    responder.acknowledge(incident.id, "ana", "bo")
    live.clock.advance(500)
    assert responder.escalate_due() == 0
    assert incident.summary()["assignee"] == "bo" and incident.acknowledged["by"] == "ana"
    with pytest.raises(ValueError):
        responder.acknowledge(incident.id, "  ")


def test_loki_is_read_from_where_the_last_pull_stopped():
    asked = []

    def get(path, params):
        asked.append((params["start"], params["end"]))
        values = [[str(params["start"] + i), f"line {i}"] for i in range(3)]
        result = [{"stream": {"service": "cart", "level": "error"}, "values": values}]
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": {"result": result}})
    loki = Loki("http://loki:3100", "{}", get=get)
    rows = loki.pull(T0)
    loki.pull(T0 + MINUTE)
    assert len(rows) == 3 and rows[0][0] == "cart" and rows[0][2:4] == ("line 0", "error")
    assert asked[1][0] == asked[0][1]               # no gap and no overlap


# ----------------------------------------------------------------------- what is kept


def test_what_older_versions_kept_is_moved_over(tmp_path):
    old = {"incidents": [{"id": "INC-20260810-aaaaaa", "service": "cart", "severity": "sev2", "title": "t",
                          "started_at": T0.isoformat(), "updated_at": T0.isoformat(), "from_the_future": 1}],
           "confirmed": [GUILTY], "weights": None}
    (tmp_path / "state.json").write_text(json.dumps(old), encoding="utf-8")
    for _ in range(2):
        desk = Desk(tmp_path / "state.json", TOPOLOGY)
        assert list(desk.incidents) == ["INC-20260810-aaaaaa"] and desk.confirmed == {GUILTY}
    assert (tmp_path / "state.json").exists() and (tmp_path / "state.db").exists()


def test_a_damaged_database_is_set_aside(tmp_path):
    (tmp_path / "state.db").write_bytes(b"this is not a database" * 100)
    desk = Desk(tmp_path / "state.db", TOPOLOGY)
    desk.receive(alert())
    assert (tmp_path / "state.unreadable.db").exists() and len(Desk(tmp_path / "state.db", TOPOLOGY).incidents) == 1


def test_everything_done_is_on_record(live):
    responder = live.start()
    incident, _ = responder.desk.receive(alert())
    responder.diagnose_due()
    responder.acknowledge(incident.id, "ana")
    responder.feedback(incident.id, "confirmed", note="the pool, again; password=hunter2", by="ana")
    log = responder.desk.audit_log()
    assert [(r["actor"], r["action"]) for r in log] == [
        ("ana", "feedback: confirmed"), ("ana", "acknowledge"), ("incidentpilot (agent)", "verdict")]
    assert "hunter2" not in json.dumps(log)


def test_a_past_incident_is_recalled_with_what_was_learned(live):
    responder = live.start()
    old, _ = responder.desk.receive(alert("ledger", title="connection pool exhausted"))
    other, _ = responder.desk.receive(alert("search-api", title="slow queries"))
    for i in (old, other):
        responder.diagnose_due()
    responder.feedback(old.id, "confirmed", note="raise max_connections before the monthly close")
    said = live.pilot.recall(alert("ledger", title="pool exhausted again"), "", "")
    assert old.id in said and "monthly close" in said and other.id not in said
    assert memory.recall(responder.desk.incidents.values(), alert("ledger"), "pool exhausted", exclude=old.id) == ""


def test_a_postmortem_says_what_is_known_and_asks_for_the_rest(live):
    responder = live.start()
    incident, _ = responder.desk.receive(alert())
    responder.diagnose_due()
    draft = postmortem.render(incident)
    assert "not confirmed by anybody yet" in draft and "Acknowledged | not recorded" in draft
    live.clock.advance(12)
    responder.acknowledge(incident.id, "ana")
    responder.feedback(incident.id, "wrong", GUILTY)
    responder.desk.resolve("checkout-api-errors")
    draft = postmortem.render(incident)
    assert "verdict was wrong" in draft and GUILTY[:10] in draft and "Acknowledged | 12" in draft
    assert draft.count("To be written by the team") >= 4


def test_slack_text_cannot_notify_the_whole_channel():
    assert slack._truncate("<!channel> a & b") == "&lt;!channel&gt; a &amp; b"


# -------------------------------------------------------------------------- approvals


@pytest.fixture
def hosted(tmp_path):
    """A clone whose remote is a local folder shaped like a GitHub address."""
    remote, repo = tmp_path / "github.com" / "acme" / "shop.git", tmp_path / "clone"
    remote.mkdir(parents=True)

    def git(folder, *args):
        return subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@e.x", "-c",
                               "commit.gpgsign=false", "-c", "core.hooksPath=", *args], check=True,
                              capture_output=True, text=True).stdout.strip()
    git(remote, "init", "-q", "--bare", "-b", "main")
    subprocess.run(["git", "clone", "-q", remote.as_posix(), str(repo)], check=True, capture_output=True)
    git(repo, "checkout", "-q", "-b", "main")
    shas = []
    for text in ("POOL = 50\n", "POOL = 5\n"):
        (repo / "pool.py").write_text(text, encoding="utf-8")
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", f"set {text.strip()}")
        shas.append(git(repo, "rev-parse", "HEAD"))
    git(repo, "push", "-q", "origin", "main")
    return SimpleNamespace(repo=repo, remote=remote, git=git, bad=shas[1])


def blamed(sha):
    return SimpleNamespace(id="INC-20260810-aaaaaa", title="pool exhausted", feedback=None, pull_request="",
                           verdict={"offending_sha": sha, "confidence": 0.8, "root_cause": "the pool shrank"})


def test_an_approved_revert_is_a_pull_request_and_nothing_more(hosted):
    incident, github = blamed(hosted.bad), Service()
    proposal = remediate.propose(incident, GitRepo(hosted.repo))
    before = hosted.git(hosted.repo, "rev-parse", "HEAD"), hosted.git(hosted.repo, "status", "--porcelain")
    link = remediate.open_revert(proposal, incident, hosted.repo, "main", "ana", "tok", ("Bot", "b@e.x"), post=github)
    assert link.endswith("/pull/7") and github.sent[0]["base"] == "main" and "ana approved" in github.sent[0]["body"]
    assert hosted.git(hosted.remote, "show", f"{proposal.branch}:pool.py") == "POOL = 50"
    assert hosted.git(hosted.remote, "show", "main:pool.py") == "POOL = 5"
    assert (hosted.git(hosted.repo, "rev-parse", "HEAD"), hosted.git(hosted.repo, "status", "--porcelain")) == before
    assert len(hosted.git(hosted.repo, "worktree", "list").splitlines()) == 1
    with pytest.raises(remediate.CannotRemediate):          # the branch is there already
        remediate.open_revert(proposal, incident, hosted.repo, "main", "ana", "tok", ("Bot", "b@e.x"), post=github)


def test_a_refused_pull_request_can_be_tried_again(hosted):
    incident, github = blamed(hosted.bad), Service()
    proposal = remediate.propose(incident, GitRepo(hosted.repo))

    def attempt(post):
        return remediate.open_revert(proposal, incident, hosted.repo, "main", "ana", "tok", ("Bot", "b@e.x"), post=post)
    with pytest.raises(remediate.CannotRemediate, match="HTTP 403"):
        attempt(lambda *a: SimpleNamespace(status_code=403))
    assert "revert" not in hosted.git(hosted.remote, "branch")
    assert attempt(github).endswith("/pull/7")


def test_a_lost_answer_from_github_says_what_to_check(hosted):
    incident = blamed(hosted.bad)

    def lost(*args):
        raise TimeoutError
    with pytest.raises(remediate.CannotRemediate, match="by hand"):
        remediate.open_revert(remediate.propose(incident, GitRepo(hosted.repo)), incident, hosted.repo, "main", "ana",
                              "tok", ("Bot", "b@e.x"), post=lost)
    assert "revert" in hosted.git(hosted.remote, "branch")


def test_a_revert_that_conflicts_is_left_to_a_person(hosted):
    (hosted.repo / "pool.py").write_text("POOL = 7  # retuned\n", encoding="utf-8")
    hosted.git(hosted.repo, "commit", "-aqm", "retune")
    hosted.git(hosted.repo, "push", "-q", "origin", "main")
    github, incident = Service(), blamed(hosted.bad)
    proposal = remediate.propose(incident, GitRepo(hosted.repo))
    with pytest.raises(remediate.CannotRemediate, match="needs a person"):
        remediate.open_revert(proposal, incident, hosted.repo, "main", "ana", "tok", ("Bot", "b@e.x"), post=github)
    assert github.sent == [] and "revert" not in hosted.git(hosted.remote, "branch")


def test_nothing_is_proposed_for_a_false_alarm_or_a_verdict_called_wrong(hosted):
    repo, incident = GitRepo(hosted.repo), blamed(hosted.bad)
    for feedback in ({"verdict": "false_alarm"}, {"verdict": "wrong", "sha": None}):
        incident.feedback = feedback
        assert remediate.propose(incident, repo) is None
    incident.feedback, incident.verdict = None, {"offending_sha": "--upload-pack=x"}
    assert remediate.propose(incident, repo) is None


# ------------------------------------------------------------------------- over HTTP


def diagnosed(client) -> str:  # noqa: F811
    """Open an incident and wait for its verdict."""
    incident_id = client.post("/alerts", json=firing(), headers=TOKEN).json()["incidents"][0]["incident_id"]
    when_diagnosed(client)
    return incident_id


def ns(when: datetime) -> str:
    return str(int(when.timestamp() * 1e9))


def test_telemetry_and_changes_over_http(client):  # noqa: F811
    now, resource = utcnow(), {"attributes": [{"key": "service.name", "value": {"stringValue": "ledger"}}]}
    log_body = {"resourceLogs": [{"resource": resource, "scopeLogs": [{"logRecords": [
        {"timeUnixNano": ns(now - i * MINUTE), "body": {"stringValue": "ERROR pool exhausted" if i < 10 else "INFO posted"}}
        for i in range(60)]}]}]}
    span_body = {"resourceSpans": [{"resource": resource, "scopeSpans": [{"spans": [
        {"traceId": "t", "spanId": "a", "name": "x", "startTimeUnixNano": ns(now), "endTimeUnixNano": ns(now)}]}]}]}
    assert client.post("/v1/logs", json=log_body, headers=TOKEN).json() == {}
    assert client.post("/v1/traces", json=span_body, headers=TOKEN).status_code == 200
    assert client.post("/logs", json={"logs": [{"service": "ledger", "message": "hi"}]}, headers=TOKEN).status_code == 202
    change = client.post("/changes", json={"kind": "deploy", "service": "ledger", "title": "v9",
                                           "at": (now - 20 * MINUTE).isoformat()}, headers=TOKEN).json()
    said = client.post("/investigate", json={"at": (now - 10 * MINUTE).isoformat()}, headers=TOKEN).text
    assert change["ids"][0] in said and "pool exhausted" in said
    text = client.get("/metrics", headers=TOKEN).text
    assert "# TYPE incidentpilot_log_lines_total counter" in text and 'incidentpilot_changes_total{kind="deploy"}' in text

    assert client.post("/v1/traces", json={"resourceSpans": [1]}, headers=TOKEN).status_code == 400
    binary = {**TOKEN, "Content-Type": "application/x-protobuf"}
    empty, broken = (client.post("/v1/traces", content=c, headers=binary) for c in (b"", b"\x0a\x09"))
    assert (empty.status_code, empty.content, empty.headers["content-type"]) == (200, b"", "application/x-protobuf")
    assert broken.status_code == 400 and b"not OTLP traces" in broken.content


def test_asking_what_changed_counts_the_traces_that_just_finished(client, monkeypatch):  # noqa: F811
    from incidentpilot import store

    now, resource = utcnow(), {"attributes": [{"key": "service.name", "value": {"stringValue": "ledger"}}]}
    spans = [{"traceId": f"{i:032x}", "spanId": "a" * 16, "name": "GET /pay", "kind": 2, "startTimeUnixNano": ns(at),
              "endTimeUnixNano": ns(at + timedelta(milliseconds=50)), "status": {"code": 2 if i < 100 else 1}}
             for i in range(600) for at in [now - i * timedelta(seconds=6)]]
    body = {"resourceSpans": [{"resource": resource, "scopeSpans": [{"spans": spans}]}]}
    assert client.post("/v1/traces", json=body, headers=TOKEN).status_code == 200
    monkeypatch.setattr(store, "TRACE_IDLE", 0.0)       # they have gone quiet, and no tick has come round yet
    said = client.post("/investigate", json={"at": (now - 10 * MINUTE).isoformat()}, headers=TOKEN).text
    assert "Telemetry available: traces" in said and "ledger" in said


def test_github_signs_instead_of_sending_a_token(client, monkeypatch):  # noqa: F811
    from incidentpilot import server

    monkeypatch.setitem(server._state, "config", SimpleNamespace(github_secret="s3cret", webhook_token="test-token"))
    body = json.dumps({"action": "published", "repository": {"name": "ledger"},
                       "release": {"id": 1, "tag_name": "v3", "published_at": "2026-01-01T00:00:00Z"}}).encode()
    good = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    headers = {"X-GitHub-Event": "release", "Content-Type": "application/json"}
    assert client.post("/changes", content=body, headers={**headers, "X-Hub-Signature-256": good}).json()["accepted"] == 1
    for bad in ({"X-Hub-Signature-256": "sha256=" + "0" * 64}, {}):
        assert client.post("/changes", content=body, headers={**headers, **bad}).status_code == 401


def test_people_over_http(client):  # noqa: F811
    incident_id = diagnosed(client)
    acked = client.post(f"/incidents/{incident_id}/ack", json={"by": "ana"}, headers=TOKEN).json()
    assert acked["acknowledged"]["by"] == "ana"
    assert "Postmortem draft" in client.get(f"/incidents/{incident_id}/postmortem", headers=TOKEN).text
    offer = client.get(f"/incidents/{incident_id}/remediation", headers=TOKEN).json()
    assert offer["proposal"]["title"].startswith("Revert") and offer["enabled"] is False
    approval = {"proposal_id": offer["proposal"]["id"], "approved_by": "ana"}
    assert client.post(f"/incidents/{incident_id}/remediation", json=approval, headers=TOKEN).status_code == 409
    assert "acknowledge" in [r["action"] for r in client.get("/audit", headers=TOKEN).json()["audit"]]


def test_approving_takes_its_own_token_and_the_current_proposal(client, monkeypatch):  # noqa: F811
    from dataclasses import replace

    from incidentpilot import server

    incident_id = diagnosed(client)
    opened = []
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setitem(server._state, "config", replace(server._state["config"], open_prs=True, approver_token="boss"))
    monkeypatch.setattr(server.remediate, "open_revert", lambda *a, **k: opened.append(a) or "https://example/pull/1")
    url, boss = f"/incidents/{incident_id}/remediation", {"Authorization": "Bearer boss"}
    offer = client.get(url, headers=TOKEN).json()["proposal"]["id"]
    assert client.post(url, json={"proposal_id": offer, "approved_by": "ana"}, headers=TOKEN).status_code == 401
    assert client.post(url, json={"proposal_id": "old", "approved_by": "ana"}, headers=boss).status_code == 409
    assert opened == []
    for _ in range(2):
        done = client.post(url, json={"proposal_id": offer, "approved_by": "ana"}, headers=boss)
        assert done.json()["pull_request"] == "https://example/pull/1"
    assert len(opened) == 1


def test_every_new_route_needs_the_token(client):  # noqa: F811
    for method, path in (("get", "/metrics"), ("get", "/audit"), ("post", "/v1/logs"), ("post", "/logs"),
                         ("post", "/changes"), ("post", "/investigate"), ("get", "/incidents/INC-20260810-abcdef"),
                         ("get", "/incidents/INC-20260810-abcdef/postmortem")):
        kwargs = {"json": {}} if method == "post" else {}
        assert getattr(client, method)(path, **kwargs).status_code == 401, path


def test_the_running_service_does_not_serve_the_demo(client):  # noqa: F811
    """Its live runs cost money and ask for no token."""
    assert client.get("/demo").status_code == 404
    assert client.post("/api/demo/runs", json={"scenario": "RW-moby-03", "mode": "live"}).status_code == 404


def test_own_metrics_are_valid_exposition_text():
    m = SelfMetrics()
    m.add("incidentpilot_alerts_total", action='odd "one"\n')
    m.time("incidentpilot_diagnosis_seconds", 7)
    text = m.render()
    assert 'incidentpilot_alerts_total{action="odd \\"one\\"\\n"} 1' in text
    assert 'le="5"} 0' in text and 'le="15"} 1' in text and "incidentpilot_diagnosis_seconds_count 1" in text
