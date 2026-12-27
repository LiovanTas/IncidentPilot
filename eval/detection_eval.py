"""Does the detector notice faults, quickly, without crying wolf, and does it know when they began?

Telemetry is simulated (`incidentpilot/simulate.py`): this measures the method against known
answers, not against production traffic. It is compared with what teams usually run instead:

  generic   one threshold per metric for every service (5% errors, 1 s p99, ...), held 5 minutes
  tuned     a threshold per series, set from a clean week of that very series, held 5 minutes.
            This is better care than most alert rules ever get.

The detector was tuned on --dev worlds only. The default worlds are different ones. An earlier
version was scored once on a third set (seeds from 900,000); bugs were fixed after that, so the
version here is scored on seeds nothing has been near.

The last section goes all the way: telemetry breaks at the moment of each synthetic benchmark
incident, the detector writes the alert itself, and the ranker looks for the commit. No pager
text, so no hints in words.

    py -3.13 eval/detection_eval.py
    py -3.13 eval/detection_eval.py --dev
"""

from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))

from incidentpilot.detect import Watcher, bad_directions  # noqa: E402
from incidentpilot.gitctx import LEAD_MINUTES, GitRepo  # noqa: E402
from incidentpilot.models import parse_ts  # noqa: E402
from incidentpilot.ranking import rank_window  # noqa: E402
from incidentpilot.simulate import HOLD, METRICS, Fault, StaticRule, World  # noqa: E402

TOPOLOGY = json.loads((HERE.parent / "data" / "topology.json").read_text(encoding="utf-8"))
SERVICES = sorted(TOPOLOGY["services"])
START = datetime(2026, 3, 2, tzinfo=timezone.utc)       # a Monday
MINUTE = timedelta(minutes=1)

TUNED_MARGIN = 1.1  # times the worst five-minute stretch of a clean week

FAULTS, WEEKS, SPREADS = 240, 48, 48
SEEDS = {"dev": 10_000, "test": 2_000_000}


def tuned_limits(seed: int, service: str) -> dict:
    """Set from a clean week of the same service: just past the worst sustained stretch. The
    week is a different run of noise from the one being judged, or the rule could never fail."""
    world = World(TOPOLOGY, seed, [service], noise_seed=seed + 7_777_777)
    held = {m: [] for m in METRICS}
    for i in range(7 * 1440):
        for _, metric, _, value in world.minute(START + i * MINUTE):
            held[metric].append(value)
    out = {}
    for metric, values in held.items():
        if set(bad_directions(metric)) == {1}:
            worst = max(min(values[i:i + HOLD]) for i in range(len(values) - HOLD))
            out[service, metric] = (worst * TUNED_MARGIN, 1)
        else:       # traffic: page when it drops below the quietest stretch of the week
            worst = min(max(values[i:i + HOLD]) for i in range(len(values) - HOLD))
            out[service, metric] = (worst / TUNED_MARGIN, -1)
    return out


def one_fault(seed: int) -> dict:
    rng = random.Random(seed)
    service, metric = rng.choice(SERVICES), rng.choice(METRICS)
    slow = rng.random() < 0.4
    warm = 3 * 1440 + rng.randrange(1440)
    factor = rng.uniform(0.2, 0.6) if metric == "rps" else 10 ** rng.uniform(0.4, 1.3)
    fault = Fault(service, START + warm * MINUTE, metric, factor,
                  ramp_minutes=rng.uniform(20, 120) if slow else 0.0)
    world = World(TOPOLOGY, seed, [service], [fault])
    watcher = Watcher(TOPOLOGY)
    rules = {"generic": StaticRule(),
             "tuned": StaticRule(tuned_limits(seed, service))}
    row = {"slow": slow, "metric": metric, "factor": round(factor, 2), "detector": None,
           "generic": None, "tuned": None}
    horizon = warm + int(fault.ramp_minutes) + 60
    for i in range(horizon):
        now = START + i * MINUTE
        samples = world.minute(now)
        for shift in watcher.ingest(samples):
            if shift.metric == metric and i >= warm and row["detector"] is None:
                # A sample is judged when the next one arrives, hence detected_at and not now.
                row["detector"] = (shift.detected_at - fault.starts) / MINUTE
                row["onset_error"] = abs((shift.started_at - fault.starts) / MINUTE)
                row["covered"] = shift.earliest <= fault.starts <= shift.latest
                row["range"] = shift.range_minutes
        for name, rule in rules.items():
            for _, fired in rule.ingest(samples):
                if fired == metric and i >= warm and row[name] is None:
                    row[name] = (now - fault.starts) / MINUTE + 1
        if row["detector"] is not None and row["generic"] is not None and row["tuned"] is not None:
            break
    return row


def one_quiet_week(seed: int) -> dict:
    """Alarms in a healthy week, after one day to learn."""
    service = SERVICES[seed % len(SERVICES)]
    world, watcher = World(TOPOLOGY, seed, [service]), Watcher(TOPOLOGY)
    rules = {"generic": StaticRule(),
             "tuned": StaticRule(tuned_limits(seed, service))}
    alarms = dict.fromkeys(("detector", "generic", "tuned", "first_day"), 0)
    for i in range(8 * 1440):
        samples = world.minute(START + i * MINUTE)
        counted = i >= 1440
        alarms["detector" if counted else "first_day"] += len(watcher.ingest(samples))
        for name, rule in rules.items():
            alarms[name] += counted * len(rule.ingest(samples))
    return alarms


def one_spread(seed: int) -> bool:
    """A dependency breaks and its callers degrade: is the dependency the one named?"""
    rng = random.Random(seed)
    called = [s for s in SERVICES if any(s in v["depends_on"] for v in TOPOLOGY["services"].values())]
    service = rng.choice(called)
    warm = 1440 + rng.randrange(600)
    fault = Fault(service, START + warm * MINUTE, rng.choice(("error_rate", "latency_p99_ms")),
                  rng.uniform(4, 15), spreads=True)
    world, watcher = World(TOPOLOGY, seed, faults=[fault]), Watcher(TOPOLOGY)
    for i in range(warm + 15):
        watcher.ingest(world.minute(START + i * MINUTE))
    return any(d.service == service for d in watcher.detections())


def one_incident(job: tuple[int, dict]) -> dict:
    """Break the telemetry when a benchmark incident began; see what comes out the other end."""
    seed, record = job
    service, onset = record["alert"]["service"], parse_ts(record["alert"]["started_at"])
    fault = Fault(service, onset, "error_rate", 10.0, spreads=True)
    world, watcher = World(TOPOLOGY, seed, faults=[fault]), Watcher(TOPOLOGY)
    row = {"id": record["incident_id"], "noticed": None, "service": None, "rank": None, "none": None}
    for i in range(-1440, 30):
        now = onset + i * MINUTE
        watcher.ingest(world.minute(now))
        found = [d for d in watcher.detections() if service in d.services
                 and i >= 0 and abs(d.started_at - onset) <= 10 * MINUTE]
        if found:
            alert = found[0].to_alert(now)
            repo = GitRepo(HERE / "fixtures" / "repo").at(alert.started_at + timedelta(minutes=LEAD_MINUTES))
            ranking = rank_window(repo, alert, TOPOLOGY, 72.0, 12)
            shas = [c.sha for c in ranking.candidates]
            truth = record.get("ground_truth_sha")
            row |= {"noticed": i, "service": alert.service == service, "none": ranking.none_probability,
                    "rank": shas.index(truth) + 1 if truth in shas else None}
            break
    return row


def percent(n: int, of: int) -> str:
    return f"{n}/{of} ({n / of:.0%})"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dev", action="store_true", help="the worlds used for tuning")
    parser.add_argument("--json", type=Path, help="also write every row here")
    args = parser.parse_args()
    base, started = SEEDS["dev" if args.dev else "test"], time.perf_counter()

    with ProcessPoolExecutor(max(2, (os.cpu_count() or 4) - 4)) as pool:
        weeks = pool.map(one_quiet_week, range(base, base + WEEKS), chunksize=2)
        faults = pool.map(one_fault, range(base + 1000, base + 1000 + FAULTS), chunksize=6)
        spreads = pool.map(one_spread, range(base + 5000, base + 5000 + SPREADS), chunksize=2)
        records = [r for name in ("incidents", "negatives")
                   for r in json.loads((HERE / f"{name}.json").read_text(encoding="utf-8"))]
        whole = pool.map(one_incident, [(base + 6000 + i, r) for i, r in enumerate(records)])
        weeks, faults, spreads, whole = list(weeks), list(faults), list(spreads), list(whole)

    print(f"{'development' if args.dev else 'test'} worlds: {FAULTS} faults, {WEEKS} healthy "
          f"service-weeks, simulated\n")
    print("| | Caught | Sudden | Slow | Median delay | False alarms per service-week |")
    print("| --- | ---: | ---: | ---: | ---: | ---: |")
    for name, label in (("detector", "IncidentPilot"), ("tuned", "Threshold per series"),
                        ("generic", "One threshold per metric")):
        hit = [r for r in faults if r[name] is not None]
        quick, slow = [r for r in faults if not r["slow"]], [r for r in faults if r["slow"]]
        delay = statistics.median(r[name] for r in hit)
        print(f"| {label} | {percent(len(hit), len(faults))} "
              f"| {percent(sum(r[name] is not None for r in quick), len(quick))} "
              f"| {percent(sum(r[name] is not None for r in slow), len(slow))} "
              f"| {delay:.0f} min | {sum(w[name] for w in weeks) / WEEKS:.2f} |")
    hit = [r for r in faults if r["detector"] is not None]
    for label, group in (("sudden", [r for r in hit if not r["slow"]]),
                         ("slow", [r for r in hit if r["slow"]]), ("all", hit)):
        print(f"\n{label}: median delay {statistics.median(r['detector'] for r in group):.0f} min, "
              f"median onset error {statistics.median(r['onset_error'] for r in group):.1f} min, "
              f"true start inside the stated range {percent(sum(r['covered'] for r in group), len(group))}, "
              f"median range {statistics.median(r['range'] for r in group):.0f} min", end="")
    print(f"\n\nnamed the right service when the failure spread: {percent(sum(spreads), len(spreads))}")
    print(f"false alarms on a service's very first day, still learning: "
          f"{sum(w['first_day'] for w in weeks) / WEEKS:.2f}")
    guilty = [r for r, rec in zip(whole, records) if rec.get("ground_truth_sha")]
    innocent = [r for r, rec in zip(whole, records) if not rec.get("ground_truth_sha")]
    ranks = [r["rank"] or 99 for r in guilty]
    print(f"\nfrom metrics to commit, benchmark incidents without their alert text: "
          f"noticed {percent(sum(r['noticed'] is not None for r in guilty), len(guilty))}, "
          f"right service {percent(sum(bool(r['service']) for r in guilty), len(guilty))}, "
          f"culprit first {percent(sum(k == 1 for k in ranks), len(ranks))}, "
          f"in the top 3 {percent(sum(k <= 3 for k in ranks), len(ranks))}, "
          f"on the shortlist {percent(sum(k <= 12 for k in ranks), len(ranks))}")
    print(f"negative controls, no commit to blame: said so on "
          f"{percent(sum((r['none'] or 0) >= 0.5 for r in innocent), len(innocent))}")
    if args.dev:
        for r in whole:
            print("  ", r)
    missed = [r for r in faults if r["detector"] is None]
    if args.dev and missed:
        print("missed:", [(r["metric"], r["factor"], "slow" if r["slow"] else "sudden") for r in missed][:12])
    if args.json:
        args.json.write_text(json.dumps({"faults": faults, "weeks": weeks, "spreads": spreads,
                                         "whole": whole}), encoding="utf-8")
    print(f"{time.perf_counter() - started:.0f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
