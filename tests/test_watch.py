"""The watch page's back end: break a service, and see it noticed, explained and closed."""

from __future__ import annotations

import json
import time

import pytest

from incidentpilot.demo import watch as watch_mod
from incidentpilot.demo.workspace import FIXTURE_REPO, Pilots
from incidentpilot.simulate import StaticRule

needs_fixture = pytest.mark.skipif(not (FIXTURE_REPO / ".git").exists(), reason="fixture repo not built")


def play(fault_id: str, fix_after: int = 20, quiet: int = 5) -> list[dict]:
    """Run a whole session as fast as it goes, pressing the buttons at the given minutes."""
    fault = next(f for f in watch_mod.FAULTS if f.id == fault_id)
    session = watch_mod.Watch(fault, Pilots(), speed=1e9)
    tick, count = session._tick, 0

    def pressing(samples, watcher):
        nonlocal count
        tick(samples, watcher)
        count += 1
        if count == quiet:
            session.ask("break")
        elif count == quiet + fix_after:
            session.ask("fix")

    session._tick = pressing
    session.play()
    assert not [e for e in session.run.events if e["type"] == "error"], session.run.events[-1]
    return session.run.events


def of(events, kind):
    return [e for e in events if e["type"] == kind]


@needs_fixture
def test_a_spreading_failure_is_one_incident_pointing_at_its_source():
    events = play("inventory")
    ours = [e for e in of(events, "incident") if e["ours"]]
    assert len({e["incident"]["id"] for e in ours}) == 1
    assert ours[0]["after"] <= 5 and ours[0]["incident"]["service"] == "inventory-api"
    assert {"cart-service", "search-api"} <= set(ours[-1]["incident"]["services"])
    assert ours[-1]["incident"]["status"] == "resolved"

    broken = of(events, "broken")[0]["now"]
    assert ours[0]["onset"]["earliest"] <= broken <= ours[0]["onset"]["latest"]
    answer = of(events, "answer")[0]
    shas = [c["sha"] for c in of(events, "suspects")[-1]["candidates"]]
    assert answer["sha"] in shas and answer["rank"] == shas.index(answer["sha"]) + 1
    assert events[-1]["type"] == "end"


@needs_fixture
def test_an_outside_cause_is_not_pinned_on_a_commit():
    events = play("provider")
    assert of(events, "suspects")[-1]["none_probability"] > 0.5
    answer = of(events, "answer")[0]
    assert answer["sha"] is None and answer["cause"]


@needs_fixture
def test_the_other_faults_are_noticed_too():
    assert [e for e in of(play("cart"), "incident") if e["ours"]]
    slow = [e for e in of(play("payments", fix_after=60), "incident") if e["ours"]]
    assert slow and slow[0]["onset"]["range_minutes"] > 5        # a creep has no exact start


def test_buttons_only_work_when_they_make_sense():
    session = watch_mod.Watch(watch_mod.FAULTS[0], Pilots())
    with pytest.raises(ValueError):
        session.ask("fix")
    session.ask("break")


def test_starting_a_watch_stops_the_last_one(monkeypatch):
    monkeypatch.setattr(watch_mod.Watch, "play", lambda self: self.stopped.wait(5))
    manager = watch_mod.WatchManager(pilots=object())
    first = manager.start("cart")
    second = manager.start("inventory")
    assert first.stopped.is_set() and not second.stopped.is_set()
    with pytest.raises(KeyError):
        manager.get(first.id)
    with pytest.raises(KeyError):
        manager.start("nope")
    second.stopped.set()


@needs_fixture
def test_an_abandoned_watch_stops_by_itself(monkeypatch):
    monkeypatch.setattr(watch_mod, "ABANDONED", 0.0)
    session = watch_mod.Watch(watch_mod.FAULTS[0], Pilots())
    started = time.monotonic()
    session.play()
    assert time.monotonic() - started < 60
    assert not of(session.run.events, "tick")


def test_the_static_rule_waits_five_minutes_over_the_line():
    rule = StaticRule()
    over = [("api", "error_rate", None, 0.2)]
    assert [rule.ingest(over) for _ in range(6)] == [[], [], [], [], [("api", "error_rate")], []]
    rule.ingest([("api", "error_rate", None, 0.01)])
    assert rule.ingest(over) == []


def test_the_page_and_its_api(monkeypatch):
    from fastapi.testclient import TestClient

    from incidentpilot.demo import routes
    from incidentpilot.server import app

    def play_briefly(self):
        self._push("start", services=[], metrics=[])
        self._push("end")

    monkeypatch.setenv("INCIDENTPILOT_DEMO", "1")
    monkeypatch.setattr(watch_mod.Watch, "play", play_briefly)
    monkeypatch.setattr(routes, "watches", watch_mod.WatchManager(pilots=object()))
    client = TestClient(app)
    page = client.get("/demo/watch").text
    assert "simulated" in page.lower() and "No model is called" in page
    faults = client.get("/api/demo/watch").json()["faults"]
    assert [f["id"] for f in faults] == [f.id for f in watch_mod.FAULTS]
    watch_id = client.post("/api/demo/watch", json={"fault": "cart"}).json()["watch_id"]
    text = client.get(f"/api/demo/watch/{watch_id}/events").text
    assert [json.loads(line[6:])["type"] for line in text.splitlines() if line.startswith("data:")] == ["start", "end"]
    assert client.post(f"/api/demo/watch/{watch_id}/fix").status_code == 409
    assert client.post(f"/api/demo/watch/{watch_id}/explode").status_code == 404
    assert client.post("/api/demo/watch/nope/break").status_code == 404
    assert client.post("/api/demo/watch", json={"fault": "nope"}).status_code == 404
