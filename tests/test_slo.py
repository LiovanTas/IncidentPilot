"""Error-budget burn alerts."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from incidentpilot.slo import budget_left, burning, to_alert
from incidentpilot.store import Store

NOW = 1_790_000_040.0
TOPOLOGY = {"slo": {"availability_target": 0.999}, "services": {"ads": {"slo": {"availability_target": 0.95}}}}


def world(rate_at, hours=8, rps=50.0, service="cart") -> Store:
    """`rate_at(minutes ago)` is the share of requests failing then."""
    store = Store(":memory:")
    rows = []
    for m in range(int(hours * 60), 0, -1):
        when = datetime.fromtimestamp(NOW - m * 60, tz=timezone.utc)
        rows += [(service, "error_rate", when, rate_at(m)), (service, "rps", when, rps)]
    store.add_metrics(rows)
    return store


def test_a_fast_burn_pages_and_says_how_long_is_left():
    [b] = burning(world(lambda m: 0.05 if m <= 60 else 0.0001), TOPOLOGY, NOW)
    assert b.rule.severity == "sev1" and b.burn == pytest.approx(50, rel=0.05)
    alert = to_alert(b, NOW)
    assert alert.severity == "sev1" and "14 hours" in alert.description


def test_a_slow_burn_is_less_urgent():
    [b] = burning(world(lambda m: 0.008), TOPOLOGY, NOW)
    assert b.rule.severity == "sev2"


@pytest.mark.parametrize("why, rate_at, options", [
    ("healthy", lambda m: 0.0002, {}),
    ("over for 40 minutes", lambda m: 0.05 if 40 < m <= 100 else 0.0, {}),
    ("one bad minute", lambda m: 0.3 if m == 1 else 0.0, {}),
    ("almost no traffic", lambda m: 0.05, {"rps": 0.001}),
    ("too little history", lambda m: 0.05, {"hours": 0.3}),
    ("a looser objective", lambda m: 0.03, {"service": "ads"}),
])
def test_what_must_not_page(why, rate_at, options):
    assert burning(world(rate_at, **options), TOPOLOGY, NOW) == [], why


def test_budget_left_says_how_much_data_it_rests_on():
    left = budget_left(world(lambda m: 0.001, hours=72), "cart", TOPOLOGY, NOW)
    assert left["days_of_data"] == 3.0 and left["budget_left_pct"] == pytest.approx(90, abs=0.5)
    assert budget_left(world(lambda m: 0.0), "web", TOPOLOGY, NOW) is None
