"""Score root-cause localisation on RCAEval, and fit its weights.

    py -3.13 eval/rcaeval/score.py                  # cross-system check on the development systems
    py -3.13 eval/rcaeval/score.py --fit            # fit on both and write rca_weights.json
    py -3.13 eval/rcaeval/score.py --held-out       # Train Ticket. Once.

AC@k is the share of cases whose true service is among the first k; Avg@5 is the mean of AC@1 to
AC@5. Both as defined in the RCAEval paper. "Cross-system" means weights fitted on one system and
scored on the other, so no number printed for a system was fitted on it.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cases import DEV, HELD_OUT, Case, Evidence, cases, fold, read_all  # noqa: E402

from incidentpilot import rca  # noqa: E402

L2 = 0.3
WORKERS = 12
WORKERS_HELD_OUT = 5             # Train Ticket's traces are ten times larger, and each worker holds a case
KIND_OF_FAULT = {"cpu": "cpu", "mem": "memory", "disk": "disk", "socket": "network", "delay": "network",
                 "loss": "network", "f1": "code", "f2": "code", "f3": "code", "f4": "code", "f5": "code"}

# The benchmark has far more resource faults than code faults. Production is the other way round, so
# each family counts the same in the fit however many cases it has.
FAMILY = {**dict.fromkeys(("cpu", "mem", "disk"), "resource"), **dict.fromkeys(("socket", "delay", "loss"), "network"),
          **dict.fromkeys(("f1", "f2", "f3", "f4", "f5"), "code")}


def system(case: Case) -> str:
    return case.suite.split("-")[1]


def matrix(e: Evidence, view: str = "given",
           sources: tuple[str, ...] = ("metric", "log", "trace")) -> tuple[np.ndarray, int | None, list[str]]:
    changes = [c for c in e.views.get(view, e.views["given"]) if c.source in sources]
    f = rca.service_features(changes, e.services, e.calls if "trace" in sources else {})
    names = list(f)
    x = np.array([[f[n][k] for k in rca.FEATURES] for n in names])
    return x, names.index(e.case.service) if e.case.service in f else None, names


def versions(e: Evidence) -> list[tuple[np.ndarray, int]]:
    """One failure as teams with different telemetry would see it. Few have all three kinds, and
    weights fitted only where everything is present would lean on whatever happened to be there."""
    have = {c.source for c in e.views["given"]}
    combos = [c for c in (("metric", "log", "trace"), ("metric", "log"), ("metric", "trace"),
                          ("log", "trace"), ("metric",)) if set(c) <= have]
    out = [matrix(e, "given", c) for c in combos] + [matrix(e, v, combos[0]) for v in ("minute", "own")] if combos else []
    return [(x, t) for x, t, _ in out if t is not None]


SIGN = np.array([-1.0 if k in rca.EXCUSES else 1.0 for k in rca.FEATURES])


def fit(data: list[Evidence], l2: float = L2) -> np.ndarray:
    """Conditional logit: the probability that the true service is picked out of its own case. Each
    weight can only have the sign that makes sense for it."""
    size_of = Counter(FAMILY[e.case.fault] for e in data)
    even = {f: len(data) / len(size_of) / n for f, n in size_of.items()}
    rows = [(x, t, even[FAMILY[e.case.fault]] / len(v)) for e in data for v in [versions(e)] for x, t in v]
    size = max(len(x) for x, _, _ in rows)
    k = len(rca.FEATURES)
    x = np.zeros((len(rows), size, k))
    real = np.zeros((len(rows), size), bool)
    truth, share = np.array([t for _, t, _ in rows]), np.array([s for _, _, s in rows])
    for i, (m, _, _) in enumerate(rows):
        x[i, :len(m)], real[i, :len(m)] = m, True
    x *= SIGN
    pick = x[np.arange(len(rows)), truth]
    ridge = l2 * share.sum() / 100

    def look(w):
        s = np.where(real, x @ w, -np.inf)
        top = s.max(1, keepdims=True)
        p = np.exp(s - top)
        total = p.sum(1, keepdims=True)
        loss = -(share * (pick @ w - top[:, 0] - np.log(total[:, 0]))).sum() + ridge * (w @ w) / 2
        return loss, -(share[:, None] * (pick - np.einsum("ij,ijk->ik", p / total, x))).sum(0) + ridge * w

    # Accelerated projected gradient, with the step found by trying.
    w = z = np.zeros(k)
    t, step = 1.0, 0.1
    for _ in range(3000):
        loss, g = look(z)
        while True:
            new = np.maximum(z - step * g, 0.0)
            d = new - z
            if look(new)[0] <= loss + g @ d + d @ d / (2 * step) + 1e-12:
                break
            step /= 2
        nt = (1 + (1 + 4 * t * t) ** 0.5) / 2
        moved = np.abs(new - w).max()
        z = new + (t - 1) / nt * (new - w) if (new - w) @ (z - new) <= 0 else new
        w, t = new, nt if z is not new else 1.0
        if moved < 1e-6:
            break
        step *= 1.1
    return w * SIGN


def fit_kinds(data: list[Evidence], l2: float = 0.02) -> dict[str, dict[str, float]]:
    """What sort of failure, given the true service: a softmax over the same features."""
    rows = [(x[t], KIND_OF_FAULT[e.case.fault]) for e in data for x, t, _ in [matrix(e)] if t is not None]
    kinds = sorted({k for _, k in rows})
    x = np.hstack([np.array([r for r, _ in rows]), np.ones((len(rows), 1))])
    y = np.array([[k == other for other in kinds] for _, k in rows], float)
    y /= y.sum(0)[None, :] * len(kinds) / len(rows)             # every kind counts the same
    w = np.zeros((x.shape[1], len(kinds)))
    for _ in range(3000):
        s = x @ w
        p = np.exp(s - s.max(1, keepdims=True))
        p /= p.sum(1, keepdims=True)
        g = x.T @ (y - p * y.sum(1, keepdims=True)) / len(rows) - l2 * np.vstack([w[:-1], np.zeros((1, len(kinds)))])
        w += 0.3 * g
    return {kind: {**{f: round(float(v), 4) for f, v in zip(rca.FEATURES, w[:-1, j])},
                   "bias": round(float(w[-1, j]), 4)} for j, kind in enumerate(kinds)}


def rank_of(e: Evidence, w: np.ndarray, view: str = "given") -> int:
    x, _, names = matrix(e, view)
    order = dict.fromkeys(fold(names[i]) for i in np.argsort(-(x @ w), kind="stable"))
    return list(order).index(fold(e.case.service)) + 1 if fold(e.case.service) in order else 10 ** 6


VIEWS = {"given": "ours", "minute": "ours, by minute", "own": "ours, own onset"}


def baro_rank(e: Evidence) -> int:
    name = fold(e.case.service)
    return e.baro.index(name) + 1 if name in e.baro else 10 ** 6


def accuracy(ranks: list[int]) -> tuple[float, float, float]:
    at = [sum(r <= k for r in ranks) / len(ranks) for k in range(1, 6)]
    return at[0], at[2], sum(at) / 5


def table(data: list[Evidence], ranks: dict[str, list[int]], by) -> None:
    groups = defaultdict(list)
    for i, e in enumerate(data):
        groups[by(e)].append(i)
    names = list(ranks)
    print(f"{'':16} {'n':>4}  " + "  ".join(f"{n:>20}" for n in names) + "    (AC@1 / AC@3 / Avg@5)")
    for key in [*sorted(groups), "all"]:
        rows = groups[key] if key != "all" else range(len(data))
        cells = []
        for n in names:
            a = accuracy([ranks[n][i] for i in rows])
            cells.append(f"{a[0]:.2f} / {a[1]:.2f} / {a[2]:.2f}")
        print(f"{str(key):16} {len(rows):4}  " + "  ".join(f"{c:>20}" for c in cells))


def load(suites, limit: int | None = None, workers: int = WORKERS) -> list[Evidence]:
    wanted = [c for s in suites for c in cases(s)[:: 1 if not limit else max(1, len(cases(s)) // limit)]]
    started = time.time()
    out = read_all(wanted, workers)
    print(f"{len(out)} cases ready in {time.time() - started:.0f}s", flush=True)
    return out


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--suites", nargs="*", default=None)
    p.add_argument("--limit", type=int, help="about this many cases from each suite")
    p.add_argument("--fit", action="store_true")
    p.add_argument("--held-out", action="store_true")
    p.add_argument("--misses", action="store_true", help="show what beat the true service")
    a = p.parse_args()

    if a.held_out:
        data = load(HELD_OUT, workers=WORKERS_HELD_OUT)
        w = np.array([rca.shipped()["weights"][k] for k in rca.FEATURES])
        ranks = {label: [rank_of(e, w, v) for e in data] for v, label in VIEWS.items()}
        ranks["BARO"] = [baro_rank(e) for e in data]
        table(data, ranks, lambda e: e.case.suite)
        table([e for e in data if e.case.suite == "RE2-TT"],
              {n: [r for r, e in zip(v, data) if e.case.suite == "RE2-TT"] for n, v in ranks.items()},
              lambda e: e.case.fault)
        return 0

    data = load(a.suites or DEV, a.limit)
    names = sorted({system(e.case) for e in data})
    if a.fit:
        w = fit(data)
        kinds = fit_kinds(data)
        rca.WEIGHTS_PATH.write_text(json.dumps({
            "about": "Fitted by eval/rcaeval/score.py on RCAEval's Online Boutique and Sock Shop cases.",
            "cases": len(data), "weights": {k: round(float(v), 4) for k, v in zip(rca.FEATURES, w)},
            "kinds": kinds}, indent=1) + "\n", encoding="utf-8")
        print("wrote", rca.WEIGHTS_PATH)
        return 0

    with ProcessPoolExecutor(len(names)) as pool:
        cross = dict(zip(names, pool.map(fit, [[e for e in data if system(e.case) != n] or data for n in names])))
    ranks = {label: [rank_of(e, cross[system(e.case)], v) for e in data] for v, label in VIEWS.items()}
    ranks["BARO"] = [baro_rank(e) for e in data]
    ours = ranks["ours"]
    table(data, ranks, lambda e: e.case.suite)
    print()
    table(data, ranks, lambda e: e.case.fault)
    off = sorted(abs(e.own_onset - e.onset) for e in data if e.own_onset is not None)
    print(f"\nown onset: found in {len(off)} of {len(data)}, off by {off[len(off) // 2]:.0f}s in the middle case, "
          f"within a minute in {sum(o <= 60 for o in off) / len(data):.0%}")
    print("weights:", {k: [round(float(cross[n][i]), 2) for n in names] for i, k in enumerate(rca.FEATURES)})
    if a.misses:
        for e, r in sorted(zip(data, ours), key=lambda z: -z[1]):
            if r > 1:
                x, t, ns = matrix(e)
                top = ns[int(np.argmax(x @ cross[system(e.case)]))]
                def show(n):
                    return ", ".join(f"{c.kind}:{c.what[:28]}={c.strength:.1f}" for c in sorted(
                        (c for c in e.views["given"] if c.service == n), key=lambda c: -c.strength)[:5])
                print(f"{e.case.folder} rank {r}\n    true {e.case.service}: {show(e.case.service)}\n"
                      f"    top  {top}: {show(top)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
