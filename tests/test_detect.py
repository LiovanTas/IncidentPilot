"""The detector: quiet when healthy, quick when not, and honest about when it began."""

from __future__ import annotations

import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from incidentpilot.detect import DECLARE, MAX_CAUTION, Series, Watcher, bad_directions
from incidentpilot.simulate import Fault, World

TOPOLOGY = json.loads((Path(__file__).resolve().parents[1] / "data" / "topology.json")
                      .read_text(encoding="utf-8"))
START = datetime(2026, 3, 2, tzinfo=timezone.utc)
MINUTE = timedelta(minutes=1)


def run(series: Series, values, start: int = 0):
    """Feed one value a minute. Returns [(minute, shift)]."""
    return [(i, s) for i, v in enumerate(values, start)
            if (s := series.add(START + i * MINUTE, v)) is not None]


def noisy(level: float, n: int, spread: float = 0.05, seed: int = 1) -> list[float]:
    rng = random.Random(seed)
    return [level * (1 + rng.gauss(0, spread)) for _ in range(n)]


def test_a_steady_series_stays_quiet():
    assert run(Series("api", "latency_p99_ms"), noisy(200, 2000)) == []


def test_a_jump_is_caught_in_minutes_and_dated_to_the_minute():
    found = run(Series("api", "latency_p99_ms"), noisy(200, 300) + noisy(900, 20, seed=2))
    assert len(found) == 1
    minute, shift = found[0]
    assert minute - 300 <= 4
    assert abs((shift.started_at - START) / MINUTE - 300) <= 1
    assert shift.earliest <= START + 300 * MINUTE <= shift.latest
    assert shift.before == pytest.approx(200, rel=0.1) and shift.after == pytest.approx(900, rel=0.2)


def test_a_slow_climb_is_dated_to_where_it_started_with_a_wider_range():
    climb = [v * (1 + 3 * i / 60) for i, v in enumerate(noisy(200, 60, seed=3))]
    found = run(Series("api", "latency_p99_ms"), noisy(200, 300) + climb)
    assert found
    shift = found[0][1]
    assert shift.earliest <= START + 300 * MINUTE <= shift.latest
    assert shift.range_minutes > 5


@pytest.mark.parametrize("minutes", [1, 2])
def test_a_short_spike_never_pages(minutes):
    values = noisy(200, 300) + [5000.0] * minutes + noisy(200, 100, seed=4)
    assert run(Series("api", "latency_p99_ms"), values) == []


def test_no_threshold_is_needed_for_the_scale_of_a_metric():
    for level in (0.002, 40.0, 3e6):
        found = run(Series("api", "queue_depth"), noisy(level, 300) + noisy(level * 5, 10, seed=5))
        assert len(found) == 1, level


def test_harmless_directions_are_ignored():
    assert run(Series("api", "error_rate"), noisy(0.05, 300) + noisy(0.001, 60)) == []
    assert run(Series("api", "cache_hit_ratio"), noisy(0.94, 300) + noisy(0.02, 10))
    assert set(bad_directions("something_new")) == {1, -1}


def test_traffic_dropping_matters_more_than_traffic_rising():
    assert run(Series("api", "rps"), noisy(1000, 300) + noisy(1250, 60, seed=6)) == []
    assert run(Series("api", "rps"), noisy(1000, 300) + noisy(600, 15, seed=6))


def test_it_recovers_only_after_staying_normal_and_can_fire_again():
    series = Series("api", "latency_p99_ms")
    run(series, noisy(200, 300) + noisy(900, 15, seed=2))
    assert series.shift is not None
    run(series, [200.0, 200.0, 900.0, 200.0], start=315)
    assert series.shift is not None         # not steady yet
    run(series, noisy(200, 10, seed=7), start=319)
    assert series.shift is None
    assert run(series, noisy(200, 60, seed=8) + noisy(900, 10, seed=9), start=329)


def test_a_change_that_lasts_becomes_the_new_normal():
    series = Series("api", "latency_p99_ms")
    run(series, noisy(200, 300) + noisy(500, 480, seed=2))
    assert series.shift is None
    assert series.level == pytest.approx(500, rel=0.1)


def test_a_gap_in_yesterdays_history_is_not_an_incident():
    series = Series("api", "latency_p99_ms")
    first = noisy(200, 1440)
    for i, v in enumerate(first):
        if not 600 <= i < 720:                                  # monitoring was down for two hours
            series.add(START + i * MINUTE, v)
    assert run(series, noisy(200, 1440, seed=11), start=1440) == []


def test_a_step_down_is_not_mistaken_for_a_trend():
    values = noisy(0.05, 400) + noisy(0.01, 300, seed=12)
    assert run(Series("api", "error_rate"), values) == []


def test_a_new_series_asks_for_more_evidence_than_an_old_one():
    young, old = Series("api", "rps"), Series("api", "rps")
    run(young, noisy(100, 70))
    run(old, noisy(100, 900))
    assert young._limit() > 1.5 * old._limit() / max(1.0, old._limit() / DECLARE)


@pytest.mark.parametrize("metric, trickle, failing", [("error_rate", 0.0004, 0.2), ("log_errors_per_min", 0.4, 40.0)])
def test_a_metric_that_is_normally_zero(metric, trickle, failing):
    """What a healthy error rate looks like, and it must neither crash nor make a stray error news."""
    healthy = Series("api", metric)
    assert run(healthy, [0.0] * 300 + [trickle] * 8 + [0.0] * 60) == []
    [(_, shift)] = run(healthy, [failing] * 10, start=368)
    assert shift.before == 0.0 and shift.after == failing
    assert abs((shift.started_at - (START + 368 * MINUTE)).total_seconds()) <= 60
    assert (shift.detected_at - shift.started_at) <= timedelta(minutes=6)


def test_bad_input_is_ignored():
    series = Series("api", "latency_p99_ms")
    run(series, noisy(200, 60))
    before = len(series.values)
    assert series.add(START + 70 * MINUTE, float("nan")) is None
    assert series.add(START + 5 * MINUTE, 9999.0) is None       # an hour late
    assert len(series.values) == before


def test_false_alarms_quieten_a_series_but_never_silence_it():
    watcher = Watcher()
    watcher.ingest([("api", "error_rate", START, 0.01), ("api", "rps", START, 50.0)])
    for _ in range(20):
        assert watcher.false_alarm(["api/error_rate"]) == ["api/error_rate"]
    series = watcher.series["api", "error_rate"]
    assert series.caution == MAX_CAUTION and series._limit() <= 2 * DECLARE * MAX_CAUTION
    assert watcher.series["api", "rps"].caution == 1.0
    fresh = Series("api", "error_rate")
    fresh.caution = MAX_CAUTION
    assert run(fresh, noisy(0.01, 300) + noisy(0.2, 20, seed=3))


def test_a_spreading_failure_points_at_the_dependency_not_the_callers():
    fault = Fault("inventory-api", START + 400 * MINUTE, "error_rate", 12.0, spreads=True)
    world, watcher = World(TOPOLOGY, seed=5, faults=[fault]), Watcher(TOPOLOGY)
    for i in range(415):
        watcher.ingest(world.minute(START + i * MINUTE))
    detections = [d for d in watcher.detections() if "inventory-api" in d.services]
    assert len(detections) == 1
    detection = detections[0]
    assert detection.service == "inventory-api"
    assert {"cart-service", "checkout-api", "search-api"} & set(detection.services)

    alert = detection.to_alert(START + 415 * MINUTE)
    assert alert.service == "inventory-api" and "error_rate" in alert.title
    assert alert.metrics["error_rate_after"] > alert.metrics["error_rate_before"]
    assert abs((alert.started_at - fault.starts) / MINUTE) <= 2
    caller = detection.to_alert(START + 415 * MINUTE, detection.services[1])
    assert caller.service == detection.services[1] and caller.fingerprint != alert.fingerprint


def test_the_number_of_series_is_bounded(monkeypatch):
    monkeypatch.setattr("incidentpilot.detect.MAX_SERIES", 3)
    watcher = Watcher()
    watcher.ingest([(f"pod-{i}", "rps", START, 1.0) for i in range(10)])
    watcher.ingest([("pod-0", "rps", START + MINUTE, 1.0)])     # the ones it has keep working
    assert len(watcher.series) == 3 and len(watcher.series["pod-0", "rps"].values) == 1


def test_unrelated_failures_are_separate_problems():
    faults = [Fault("ledger", START + 400 * MINUTE, "error_rate", 12.0),
              Fault("search-api", START + 400 * MINUTE, "error_rate", 12.0)]
    world, watcher = World(TOPOLOGY, seed=6, faults=faults), Watcher(TOPOLOGY)
    for i in range(410):
        watcher.ingest(world.minute(START + i * MINUTE))
    assert {"ledger", "search-api"} <= {d.service for d in watcher.detections()}
