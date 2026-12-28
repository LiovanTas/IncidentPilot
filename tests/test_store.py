"""Traces, changes and the store that holds everything."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from incidentpilot.changes import ChangeEvent, parse_change
from incidentpilot.logs import log_changes
from incidentpilot.store import Store
from incidentpilot.traces import Dist, PeerGuesser, Span, TraceStats, merge_topology

T0 = 1_790_000_040.0            # on a minute


def at(seconds: float) -> datetime:
    return datetime.fromtimestamp(T0 + seconds, tz=timezone.utc)


def request(trace="t1", start=T0, wire=2.0, work=10.0, failed=False):
    """web calls cart; cart works for `work` ms; the network costs `wire` ms."""
    return [
        Span(trace, "a", "", "web", "GET /cart", start, 20 + wire + work, failed),
        Span(trace, "b", "a", "web", "cart.Cart/Get", start + 0.005, wire + work, failed),
        Span(trace, "c", "b", "cart", "cart.Cart/Get", start + 0.006, work, failed),
    ]


# ---------------------------------------------------------------------------- traces


def test_time_is_charged_to_whoever_spent_it():
    stats = TraceStats()
    stats.add_trace(request(wire=50, work=10))
    assert stats.work["web"].own.quantile(0.5) == pytest.approx(20, rel=0.1)
    assert stats.work["cart"].own.quantile(0.5) == pytest.approx(10, rel=0.1)
    assert stats.calls["web", "cart"].wire.quantile(0.5) == pytest.approx(50, rel=0.1)


def test_an_error_counts_where_it_began_and_not_against_its_callers():
    stats = TraceStats()
    stats.add_trace(request(failed=True))
    assert stats.work["cart"].errors == 1 and stats.work["web"].errors == 0
    assert stats.calls["web", "cart"].errors == 1


def test_parallel_calls_are_not_counted_twice():
    stats = TraceStats()
    stats.add_trace([Span("t", "a", "", "web", "GET /", T0, 100),
                     Span("t", "b", "a", "cart", "x", T0 + 0.01, 80), Span("t", "c", "a", "ads", "y", T0 + 0.01, 80)])
    assert stats.calls["web", "cart"].wire.quantile(0.5) == pytest.approx(20, rel=0.1)


def test_a_silent_callee_is_named_from_the_operation():
    guess = PeerGuesser(["frontend", "cartservice", "ads"])
    stats = TraceStats()
    stats.add_trace([Span("t", "a", "", "frontend", "GET /", T0, 30),
                     Span("t", "b", "a", "frontend", "shop.CartService/GetCart", T0, 25, True)], guess)
    assert stats.calls["frontend", "cartservice"].errors == 1
    assert stats.work["cartservice"].errors == 1 and stats.work["frontend"].errors == 0
    assert guess("frontend", "render page") == ""


def test_the_service_map_comes_from_calls_and_keeps_what_people_wrote():
    stats = TraceStats()
    for i in range(5):
        stats.add_trace(request(f"t{i}"))
    declared = {"services": {"web": {"owner": "#shop", "depends_on": ["auth"]}}}
    merged = merge_topology(declared, stats.dependencies())
    assert merged["services"]["web"] == {"owner": "#shop", "depends_on": ["auth", "cart"]}
    assert "cart" in merged["services"] and declared["services"]["web"]["depends_on"] == ["auth"]


def test_quantiles_survive_merging():
    a, b = Dist(), Dist()
    for ms in range(1, 101):
        (a if ms % 2 else b).add(ms)
    a.merge(b)
    assert a.n == 100 and a.quantile(0.9) == pytest.approx(90, rel=0.1)


# --------------------------------------------------------------------------- changes


def test_changes_from_every_supported_tool():
    [gh] = parse_change({"repository": {"name": "cart"}, "deployment": {"id": 9, "sha": "abc", "ref": "v2", "creator": {"login": "ana"}},
                         "deployment_status": {"state": "success", "environment": "production", "created_at": "2026-01-02T03:04:05Z"}},
                        "deployment_status")
    assert (gh.kind, gh.service, gh.sha, gh.actor, gh.id) == ("deploy", "cart", "abc", "ana", "deploy-gh9")
    [argo] = parse_change({"app": {"metadata": {"name": "cart"}, "status": {
        "history": [{"revision": "old"}, {"revision": "new"}],
        "operationState": {"phase": "Succeeded", "finishedAt": "2026-01-02T03:04:05Z", "syncResult": {"revision": "new"}}}}})
    assert (argo.sha, argo.previous_sha) == ("new", "old")
    [flag] = parse_change({"_links": {}, "member": {"firstName": "Ana"}, "date": 1767323045000, "title": "Ana turned on fast-pay"})
    assert flag.kind == "flag" and flag.actor == "Ana" and flag.at.year == 2026
    [pod] = parse_change({"reason": "OOMKilling", "message": "Memory cgroup out of memory",
                          "involvedObject": {"kind": "Pod", "name": "cart-7d9f8b6c5-x2x4z"}, "lastTimestamp": "2026-01-02T03:04:05Z"})
    assert (pod.kind, pod.service) == ("infra", "cart")
    assert len(parse_change({"changes": [{"title": "a", "kind": "config"}, {"title": "b", "kind": "nonsense"}]})) == 2


@pytest.mark.parametrize("event, payload", [
    ("deployment_status", {"deployment": {}, "deployment_status": {"state": "failure", "environment": "production"}}),
    ("deployment_status", {"deployment": {}, "deployment_status": {"state": "success", "environment": "staging"}}),
    ("push", {}),
])
def test_what_did_not_reach_production_is_not_a_change(event, payload):
    assert parse_change(payload, event) == []


def test_an_empty_change_is_refused():
    with pytest.raises(ValueError):
        parse_change({"service": "cart"})


# ----------------------------------------------------------------------------- store


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "telemetry.db")
    yield s
    s.close()


def test_metrics_are_averaged_by_minute(store):
    store.add_metrics([("cart", "rps", at(0), 10.0), ("cart", "rps", at(30), 20.0)])
    store.add_metrics([("cart", "rps", at(45), 30.0), ("cart", "rps", at(60), 7.0)])
    assert store.series("cart", "rps", T0, T0 + 120) == ([T0, T0 + 60], [20.0, 7.0])
    assert store.series("cart", "nothing", T0, T0 + 120) == ([], [])


def test_logs_are_counted_in_full_and_kept_in_part(store):
    for minute in range(10):
        store.add_logs([("cart", T0 + minute * 60 + i / 10, f"served request {i}", None, "") for i in range(200)])
    store.add_logs([("cart", T0 + 600 + i, f"ERROR db timeout after {i}ms password=hunter2", None, "tr1") for i in range(50)])
    counts, patterns, minutes = store.log_counts(T0, T0 + 600, T0 + 660)
    top = log_changes(counts, patterns, minutes, 1)[0]
    assert top.kind == "new" and top.count == 50 and "db timeout" in top.pattern and minutes == 10
    found = store.search_logs(T0, T0 + 700, "cart", "db TIMEOUT", "error")
    assert len(found) == 30 and "hunter2" not in found[0].message
    assert len(store.search_logs(T0, T0 + 600, limit=500)) == 30       # three a minute of 2,000
    assert store.search_logs(T0, T0 + 700, text="100%_") == []


def test_patterns_outlive_a_restart(tmp_path):
    first = Store(tmp_path / "t.db")
    first.add_logs([("cart", T0, "WARN pool at 91 percent for user ana", None, "")])
    first.close()
    again = Store(tmp_path / "t.db")
    assert again.add_logs([("cart", T0 + 60, "WARN pool at 95 percent for user bob", None, "")]) == 0
    again.close()


def test_a_trace_is_counted_once_however_its_spans_arrive(store):
    a, b, c = request(work=30)
    store.add_spans([c], now=0)
    store.add_spans([a], now=5)
    store.add_spans([b], now=10)
    assert not store.trace_stats(T0, T0 + 60).work
    store.finish_traces(now=30)
    stats = store.trace_stats(T0, T0 + 60)
    assert stats.calls["web", "cart"].calls == 1 and stats.work["cart"].requests == 1
    store.add_spans(request("t2"), now=40)
    store.finish_traces(force=True)
    assert store.trace_stats(T0, T0 + 60).calls["web", "cart"].calls == 2


def test_failed_traces_are_kept_whole_and_ordinary_ones_mostly_are_not(store):
    for i in range(40):
        store.add_spans(request(f"ok{i}"), now=0)
    store.add_spans(request("bad", failed=True), now=0)
    store.finish_traces(force=True)
    found = store.find_traces(T0, T0 + 60, "cart", errors_only=True)
    assert [t[0].trace_id for t in found] == ["bad"] and len(found[0]) == 3
    assert len(store.find_traces(T0, T0 + 60, limit=20)) <= 2


def test_traces_and_logs_are_watched_like_metrics(store):
    for i in range(20):
        store.add_spans(request(f"t{i}", failed=i < 5), now=0)
    store.finish_traces(force=True)
    store.add_logs([("cart", T0 + 1, "ERROR nope", None, "")])
    got = {(s, m): v for s, m, _, v in store.derived_metrics(T0, T0 + 60)}
    assert got["cart", "trace_error_rate"] == 0.25 and got["web", "trace_error_rate"] == 0
    assert got["cart", "log_errors_per_min"] == 1


def test_changes_come_back_newest_first_and_for_one_service(store):
    store.add_change(ChangeEvent(at(0), "deploy", "v1", "cart", sha="aaa"))
    store.add_change(ChangeEvent(at(60), "flag", "fast-pay on"))
    store.add_change(ChangeEvent(at(120), "deploy", "v7", "web"))
    assert [c.title for c in store.changes(T0, T0 + 600)] == ["v7", "fast-pay on", "v1"]
    assert [c.title for c in store.changes(T0, T0 + 600, "cart")] == ["fast-pay on", "v1"]


def test_old_telemetry_is_forgotten_raw_lines_first(store):
    now = T0 + timedelta(days=5).total_seconds()
    store.add_metrics([("cart", "rps", at(0), 1.0)])
    store.add_logs([("cart", T0, "ERROR x", None, "")])
    store.prune(now, days=8, raw_days=3)
    assert store.search_logs(T0, now) == [] and store.series("cart", "rps", T0, now)[1] == [1.0]
    assert store.log_counts(T0, T0, now)[0]
    store.prune(now, days=1)
    assert store.series("cart", "rps", T0, now) == ([], [])
