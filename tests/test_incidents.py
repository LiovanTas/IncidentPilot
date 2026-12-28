"""One outage, one incident; verdicts that are revised; feedback that changes things, a little."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from incidentpilot.detect import Watcher
from incidentpilot.feedback import FURTHEST, TYPICAL, learn
from incidentpilot.incidents import MAX_DIAGNOSES, Desk
from incidentpilot.live import Prometheus, Responder, parse_samples, run_forever
from incidentpilot.models import Alert, CommitCandidate, Diagnosis, ImpactEstimate, IncidentResult
from incidentpilot.pipeline import AgentConfigError
from incidentpilot.ranking import FEATURES, shipped_weights
from incidentpilot.simulate import Fault, World

TOPOLOGY = json.loads((Path(__file__).resolve().parents[1] / "data" / "topology.json")
                      .read_text(encoding="utf-8"))
T0 = datetime(2026, 8, 10, 9, 0, tzinfo=timezone.utc)
MINUTE = timedelta(minutes=1)
GUILTY, INNOCENT = "a" * 40, "b" * 40


class Clock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, minutes: float):
        self.now += minutes * MINUTE


def alert(service="checkout-api", at=T0, fingerprint=None, severity="sev2", title="errors") -> Alert:
    return Alert(fingerprint=fingerprint or f"{service}-{title}", source="test", service=service,
                 severity=severity, title=title, started_at=at)


def candidate(sha: str, words: float) -> CommitCandidate:
    return CommitCandidate(sha=sha, author="x", authored_at=T0, subject=f"change {sha[:3]}", score=0.4,
                           features={**dict.fromkeys(FEATURES, 0.0), "words": words})


class FakePilot:
    """Stands in for the pipeline: blames whatever it is told to, and counts being asked."""

    def __init__(self, blames=GUILTY, has_key=True, broken=False):
        self.config = SimpleNamespace(has_anthropic_key=has_key)
        self.blames, self.broken = blames, broken
        self.asked, self.announced = [], []
        self.weights = self.confirmed = None

    def handle(self, alert, use_agent=True, on_event=None, incident_id=None, now=None):
        self.asked.append((alert.service, use_agent))
        if self.broken and use_agent:
            raise AgentConfigError("bad key")
        return IncidentResult(
            incident_id=incident_id, alert=alert, runbooks=[],
            candidates=[candidate(INNOCENT, 1.0), candidate(GUILTY, 0.2)],
            diagnosis=Diagnosis(root_cause="x", offending_sha=self.blames, confidence=0.8, reasoning=""),
            impact=ImpactEstimate(0, 0, 0, 0, 0, 0))

    def publish(self, result, announce=True):
        self.announced.append(announce)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def desk(tmp_path, clock):
    return Desk(tmp_path / "state.json", TOPOLOGY, clock)


# ------------------------------------------------------------------- grouping


def test_an_outage_with_five_alerts_is_one_incident(desk, clock):
    first, action = desk.receive(alert("cart-service"))
    assert action == "opened"
    for service in ("checkout-api", "web-frontend"):
        clock.advance(1)
        same, action = desk.receive(alert(service, at=clock()))
        assert (same.id, action) == (first.id, "joined")
    assert desk.receive(alert("cart-service"))[1] == "repeated"
    assert desk.receive(alert("cart-service", title="latency"))[1] == "joined"
    assert len(desk.incidents) == 1


def test_the_incident_moves_to_the_dependency_when_that_fails_too(desk, clock):
    incident, _ = desk.receive(alert("checkout-api"))
    clock.advance(4)
    desk.receive(alert("payments-worker", at=T0 + 2 * MINUTE))
    assert incident.service == "payments-worker"
    assert "Now pointing at payments-worker" in incident.timeline[-1]["what"]
    assert incident.lead_alert().service == "payments-worker"
    assert "checkout-api" in incident.lead_alert().description


def test_unrelated_or_much_later_failures_open_their_own(desk, clock):
    desk.receive(alert("ledger"))
    assert desk.receive(alert("search-api"))[1] == "opened"
    clock.advance(180)
    assert desk.receive(alert("payments-worker", at=clock()))[1] == "opened"


def test_it_ends_when_every_alert_has_cleared_and_reopens_if_one_comes_back(desk, clock):
    incident, _ = desk.receive(alert("cart-service"))
    desk.receive(alert("checkout-api"))
    desk.resolve("cart-service-errors")
    assert incident.status == "open"
    desk.resolve("checkout-api-errors")
    assert incident.status == "resolved"
    clock.advance(5)
    assert desk.receive(alert("cart-service"))[0] is incident and incident.status == "open"
    desk.resolve("cart-service-errors")
    clock.advance(60)
    assert desk.receive(alert("cart-service", at=clock()))[1] == "opened"


# ----------------------------------------------------------------- re-diagnosis


def test_a_verdict_is_revised_only_for_a_reason_and_not_forever(desk, clock):
    pilot = FakePilot()
    responder = Responder(pilot, desk, Watcher(TOPOLOGY), clock)
    incident, _ = desk.receive(alert("checkout-api", severity="sev3"))
    assert responder.diagnose_due() == 1
    assert responder.diagnose_due() == 0                        # nothing changed

    desk.receive(alert("payments-worker", severity="sev3"))
    assert responder.diagnose_due() == 0                        # too soon after the last one
    clock.advance(3)
    assert responder.diagnose_due() == 1                        # the source moved
    assert pilot.asked[-1][0] == "payments-worker"
    assert pilot.announced == [True, False]                     # same commit: no second post

    clock.advance(3)
    desk.receive(alert("payments-worker", severity="sev1", title="worse"))
    pilot.blames = INNOCENT
    assert responder.diagnose_due() == 1
    assert "changed its mind" in incident.timeline[-1]["what"] and pilot.announced[-1] is True
    clock.advance(3)
    desk.receive(alert("ledger", severity="sev1"))              # another change, but at the cap
    assert incident.diagnoses == MAX_DIAGNOSES and responder.diagnose_due() == 0


def test_two_alerts_arriving_together_pay_for_one_diagnosis(desk):
    incident, _ = desk.receive(alert())
    assert desk.begin_diagnosis(incident.id, "new incident") is not None
    assert desk.begin_diagnosis(incident.id, "new incident") is None


def test_an_interrupted_diagnosis_is_tried_again(tmp_path, clock):
    class Flaky(FakePilot):
        def handle(self, *args, **kwargs):
            if not self.asked:
                self.asked.append("lost")
                raise RuntimeError("disk I/O error")
            return super().handle(*args, **kwargs)

    responder = Responder(Flaky(), Desk(tmp_path / "s.json", TOPOLOGY, clock), Watcher(TOPOLOGY), clock)
    incident, _ = responder.desk.receive(alert())
    assert responder.diagnose_due() == 0 and "RuntimeError" in str(incident.timeline)
    assert responder.due() == []                    # not again at once
    clock.now += 3 * MINUTE
    assert responder.diagnose_due() == 1 and incident.verdict

    # The process is stopped half way, and comes back.
    second, _ = responder.desk.receive(alert(service="search", fingerprint="other"))
    assert responder.desk.begin_diagnosis(second.id, "new incident")
    clock.now += 3 * MINUTE
    assert responder.due() == []                    # still running, however long it takes
    assert Desk(tmp_path / "s.json", TOPOLOGY, clock).due(second.id) == "the last attempt did not finish"


def test_a_broken_agent_key_still_gets_somebody_an_answer(desk, clock):
    pilot = FakePilot(broken=True)
    responder = Responder(pilot, desk, Watcher(TOPOLOGY), clock)
    incident, _ = desk.receive(alert())
    assert responder.diagnose_due() == 1
    assert [agent for _, agent in pilot.asked] == [True, False] and incident.verdict


def test_unprompted_agent_runs_are_capped_per_hour(desk, clock):
    pilot = FakePilot()
    responder = Responder(pilot, desk, Watcher(TOPOLOGY), clock, agent_runs_per_hour=2)
    for service in ("ledger", "search-api", "auth-gateway"):
        desk.receive(alert(service))
    responder.diagnose_due()
    assert sorted(agent for _, agent in pilot.asked) == [False, True, True]
    clock.advance(61)
    assert responder._may_run_agent()


# -------------------------------------------------------------------- feedback


def test_a_correction_moves_the_weights_towards_the_right_answer():
    rows = [{"sha": c.sha, "features": c.features} for c in (candidate(GUILTY, 2.0), candidate(INNOCENT, 0.1))]
    before = shipped_weights()
    after = learn(before, rows, GUILTY)
    assert after.weights["words"] > before.weights["words"]
    assert after.weights["area"] == before.weights["area"]      # said nothing about that
    assert learn(before, rows, INNOCENT).weights["words"] < before.weights["words"]
    assert learn(before, rows, "c" * 40) is before


def test_no_amount_of_bad_feedback_can_wreck_the_ranker():
    rows = [{"sha": c.sha, "features": {k: 50.0 * v for k, v in c.features.items()}}
            for c in (candidate(GUILTY, 2.0), candidate(INNOCENT, 0.1))]
    weights = shipped_weights()
    for _ in range(500):
        weights = learn(weights, rows, INNOCENT)
    for name, shipped in shipped_weights().weights.items():
        assert abs(weights.weights[name] - shipped) <= FURTHEST * max(abs(shipped), TYPICAL) + 1e-9
    assert weights.weights["words"] > 0


def test_feedback_is_remembered_across_a_restart(desk, tmp_path, clock):
    responder = Responder(FakePilot(blames=INNOCENT), desk, Watcher(TOPOLOGY), clock)
    incident, _ = desk.receive(alert())
    responder.diagnose_due()
    outcome = responder.feedback(incident.id, "wrong", GUILTY[:10])
    assert any("weights" in e for e in outcome["effects"])
    with pytest.raises(ValueError):
        responder.feedback(incident.id, "confirmed")            # once only
    again = Desk(tmp_path / "state.json", TOPOLOGY, clock)
    assert again.confirmed == {GUILTY}
    assert again.weights.weights == desk.weights.weights != shipped_weights().weights
    assert again.incidents[incident.id].feedback["verdict"] == "wrong"


def test_feedback_has_to_make_sense(desk):
    incident, _ = desk.receive(alert())
    for verdict, sha in (("maybe", None), ("confirmed", None), ("wrong", "not-a-sha"), ("wrong", "abcdef1")):
        with pytest.raises(ValueError):
            desk.give_feedback(incident.id, verdict, sha)
    with pytest.raises(KeyError):
        desk.give_feedback("INC-20260810-000000", "wrong")


def test_an_unreadable_state_file_is_set_aside_not_fatal(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{not json", encoding="utf-8")
    assert Desk(path, TOPOLOGY).incidents == {}
    assert (tmp_path / "state.unreadable.json").read_text(encoding="utf-8") == "{not json"


# ---------------------------------------------------------- metrics to incident


def test_metrics_alone_open_diagnose_and_close_an_incident(desk, clock):
    fault = Fault("inventory-api", T0 + 400 * MINUTE, "error_rate", 12.0, lasts_minutes=30, spreads=True)
    world, pilot = World(TOPOLOGY, seed=5, faults=[fault]), FakePilot()
    responder = Responder(pilot, desk, Watcher(TOPOLOGY), clock)
    for i in range(460):
        clock.now = T0 + i * MINUTE
        responder.on_samples(world.minute(clock.now))
        responder.diagnose_due()
    ours = [i for i in desk.incidents.values() if "inventory-api" in i.services]
    assert len(ours) == 1
    incident = ours[0]
    assert incident.service == "inventory-api" and incident.status == "resolved"
    assert len(incident.services) > 1 and incident.verdict
    assert incident.diagnoses == 1              # callers recovering later is not new evidence
    assert "inventory-api/error_rate" in incident.series

    outcome = responder.feedback(incident.id, "false_alarm")    # after it has cleared
    assert "inventory-api/error_rate" in outcome["effects"][0]
    assert responder.watcher.series["inventory-api", "error_rate"].caution == 1.5


def test_samples_are_validated():
    now = T0
    good = parse_samples([{"service": "a", "metric": "rps", "value": 1, "at": "2026-08-10T08:59:00Z"},
                          {"service": "a", "metric": "rps", "value": "2", "at": 1786000000}], now)
    assert [s[3] for s in good] == [2.0, 1.0]                   # in time order
    for bad in ({"service": "a", "metric": "rps"}, {"service": "a", "metric": "rps", "value": "x"},
                {"service": "a", "metric": "rps", "value": 1, "at": "2026-08-10T10:00:00Z"}):
        with pytest.raises(ValueError):
            parse_samples([bad], now)


def test_prometheus_history_teaches_without_paging(desk, clock):
    """An outage in last week's history must not open an incident today."""
    calls = []

    def get(path, params):
        calls.append(path)
        if path.endswith("query_range"):
            values = [[params["start"] + 60 * i, "0.4" if 5000 < i < 5030 else "0.01"] for i in range(10080)]
            result = [{"metric": {"service": "ledger"}, "values": values}]
        else:
            result = [{"metric": {"service": "ledger"}, "value": [clock().timestamp(), "0.01"]},
                      {"metric": {}, "value": [clock().timestamp(), "9"]}]
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": {"result": result}})

    responder = Responder(FakePilot(), desk, Watcher(TOPOLOGY), clock)

    class Once:
        stopped = False

        def is_set(self):
            return self.stopped

        def wait(self, _):
            self.stopped = True

    run_forever(responder, Once(), Prometheus("http://prom:9090/", {"error_rate": "q"}, get))
    assert calls == ["/api/v1/query_range", "/api/v1/query"]
    assert list(responder.watcher.series) == [("ledger", "error_rate")]
    assert desk.incidents == {}
