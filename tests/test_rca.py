"""Telling the service that broke from the ones that only suffer for it."""

from __future__ import annotations

import pytest

from incidentpilot import rca
from incidentpilot.logs import LogChange
from incidentpilot.rca import Change, localise, log_evidence, metric_change, onset_from_series, service_features


def points(before, after, step=10.0, onset=600.0):
    n = int(onset / step)
    return [i * step for i in range(2 * n)], [before + (i % 5) * 0.01 * before for i in range(n)] + [after] * n


@pytest.mark.parametrize("name, kind", [
    ("http_request_duration_p90", "latency"), ("error_rate", "errors"), ("cpu", "cpu"), ("jvm_heap_used", "memory"),
    ("disk_used_percent", "disk"), ("rps", "traffic"), ("kafka_consumer_lag", "queue"), ("favourite_colour", None)])
def test_metric_names_say_what_they_measure(name, kind):
    assert rca.kind_of(name) == kind


def test_the_same_move_counts_for_more_on_a_steady_series():
    steady = metric_change("a", "cpu", points(50, 60), 600, 1200)
    t, v = points(50, 60)
    noisy = metric_change("a", "cpu", (t, [x + (15 if i % 2 else -15) for i, x in enumerate(v)]), 600, 1200)
    assert steady.strength > noisy.strength > 0


def test_losing_traffic_is_a_symptom_and_gaining_it_is_not():
    assert metric_change("a", "rps", points(100, 20), 600, 1200).strength > 1
    assert metric_change("a", "rps", points(100, 300), 600, 1200).strength == 0


def test_the_guard_keeps_the_first_moments_of_trouble_out_of_normal():
    t, v = points(1, 1)
    v = [1.0 + (i % 3) * 0.01 if x < 540 else 9.0 for i, x in enumerate(t)]         # it began a minute early
    late = metric_change("a", "latency", (t, v), 600, 1200)
    assert metric_change("a", "latency", (t, v), 600, 1200, guard=60).strength > late.strength


def change(service, level, pattern, example=None, before=0.0) -> LogChange:
    return LogChange(service, pattern, level, example or pattern, before, 5.0, 50, 0.0, 4.0)


def test_an_error_that_gives_an_address_is_a_failed_call_to_it():
    line = 'ERROR I/O error on POST request for "http://orders:8080/pay": refused'
    out = log_evidence([change("front-end", "error", line)], ["front-end", "orders", "user"])
    assert [(c.service, c.kind, c.caller) for c in out] == [
        ("front-end", "relayed", ""), ("orders", "call_errors", "front-end")]


@pytest.mark.parametrize("line, kind", [
    ('Order response: {"statusCode":500,"body":{"error":"Internal Server Error"}}', "relayed"),
    ("dial tcp: connect: connection refused", "relayed"),
    ("rpc error: code = Unavailable desc = transport is closing", "relayed"),
    ("ERROR KeyError: 'eu-9'", "log_errors"), ("java.lang.IllegalStateException: cart is empty", "log_errors")])
def test_an_error_passed_on_is_told_from_an_error_of_its_own(line, kind):
    [found] = log_evidence([change("web", "error", line)])
    assert found.kind == kind


def test_passing_on_an_error_speaks_for_a_service_and_not_against_it():
    changes = [Change("web", "relayed", "bad gateway", 0, 50, 7.0, "log"), Change("cart", "log_errors", "KeyError", 0, 5, 4.0, "log")]
    assert localise(changes, ["web", "cart"])[0].service == "cart"


@pytest.mark.parametrize("line", ["ERROR the user cancelled the orders page", "ERROR orders-old:80 refused",
                                  "ERROR in /srv/orders/main.py"])
def test_a_service_name_that_is_only_a_word_is_not_an_address(line):
    out = log_evidence([change("web", "error", line)], ["web", "orders", "user"])
    assert [c.service for c in out] == ["web"]


def test_informative_lines_are_kept_apart_from_errors():
    kinds = [c.kind for c in log_evidence([change("a", "error", "x"), change("a", "info", "y"),
                                           change("a", "info", "z", before=50.0)])]
    assert kinds == ["log_errors", "log", "silence"]


def test_a_dependency_in_trouble_is_an_excuse():
    changes = [Change("web", "latency", "p90", 1, 9, 4.0, "metric", 4.0),
               Change("cart", "latency", "p90", 1, 9, 4.0, "metric", 4.0)]
    f = service_features(changes, ["web", "cart"], {"web": ["cart"]})
    assert f["web"]["behind"] == 1 and f["cart"]["behind"] == 0 and f["cart"]["ahead"] == 1
    ranked = localise(changes, ["web", "cart"], {"web": ["cart"]}, weights={"latency": 1.0, "behind": -2.0})
    assert ranked[0].service == "cart" and sum(s.probability for s in ranked) == pytest.approx(1.0)


def test_the_start_is_where_most_series_changed():
    series = {("a", m): points(10, 30) for m in ("cpu", "mem", "latency")}
    series["b", "cpu"] = points(5, 5)
    assert abs(onset_from_series(series, 0, 1200) - 600) <= 15
    assert onset_from_series({("b", "cpu"): points(5, 5)}, 0, 1200) is None


def test_the_shipped_weights_make_sense():
    """More trouble never makes a service less suspect; trouble in what it calls does not make it more."""
    data = rca.shipped()
    assert set(data["weights"]) == set(rca.FEATURES)
    for name, weight in data["weights"].items():
        assert weight <= 0 if name in rca.EXCUSES else weight >= 0, name
    assert set(data["kinds"]) == {"cpu", "memory", "disk", "network", "code"}
