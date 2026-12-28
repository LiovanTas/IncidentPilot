"""Do checked verdicts beat the agent as it was? The rule, fixed on 2026-12-28 before either ran.

Both agents answer the same incidents: `agent` as published, `checked` with agent/checks.py on. The
incidents are the `fresh` suite, which no agent has seen and nobody has read. `checked` becomes the
default only if every line below passes, and the README reports the result whichever way it goes.

  safer       wrong answers it stood behind fall by at least half
  no worse    it names at most one right commit fewer
  not timid   right answers flagged for review rise by at most a tenth of the incidents
  negatives   it blames no commit confidently, and names none on at least 7 of the 8 alerts

Hoped for, but not required because thirty incidents could not show it: more right answers, and some
of the culprits the shortlist missed. The second reading costs money, so a rise in cost is expected.
"""

from __future__ import annotations

from math import comb

MOST_LOST = 1
MOST_NEEDLESS = 0.10            # the hill-climb's limit for the same thing
NEGATIVES_NAMED_NOTHING = 7


def _counts(rows: list[dict]) -> dict[str, int]:
    return {"right": sum(r["correct"] for r in rows),
            "stood behind and wrong": sum(not r["correct"] and not r["needs_human"] for r in rows),
            "flagged and right": sum(r["correct"] and r["needs_human"] for r in rows),
            "right though not on the shortlist": sum(r["correct"] and not r["truth_rank"] for r in rows)}


def by_chance(better: int, worse: int) -> float:
    """How often a coin would split the incidents the two agents disagree on at least this unevenly."""
    n = better + worse
    return min(1.0, 2 * sum(comb(n, k) for k in range(max(better, worse), n + 1)) / 2 ** n) if n else 1.0


def judge(before: list[dict], after: list[dict]) -> tuple[bool, list[str]]:
    """Whether the rule passes on one suite, and the lines that say why. Rows are paired by incident."""
    rows = {r["incident_id"]: r for r in after}
    if {r["incident_id"] for r in before} != set(rows):
        raise ValueError("the two agents did not answer the same incidents")
    fell_back = [r["incident_id"] for r in [*before, *after] if r["source"] != "agent"]
    if fell_back:
        return False, [f"no decision: the model did not answer {', '.join(sorted(set(fell_back)))}"]
    if all(r["negative"] for r in after):
        named_none = sum(r["verdict_sha"] is None for r in after)
        blamed = sum(r["verdict_sha"] is not None and not r["needs_human"] for r in after)
        checks = [(blamed == 0, f"negatives: blamed a commit confidently on {blamed} (must be 0)"),
                  (named_none >= NEGATIVES_NAMED_NOTHING, f"negatives: named none on {named_none} of {len(after)} "
                                                          f"(at least {NEGATIVES_NAMED_NOTHING})")]
        return all(ok for ok, _ in checks), [f"[{'pass' if ok else 'FAIL'}] {text}" for ok, text in checks]

    n, a, b = len(after), _counts(before), _counts(after)
    danger, needless = "stood behind and wrong", b["flagged and right"] - a["flagged and right"]
    checks = [
        (2 * b[danger] <= a[danger], f"safer: {danger} {a[danger]} -> {b[danger]} (at least halved)"),
        (a["right"] - b["right"] <= MOST_LOST, f"no worse: right {a['right']} -> {b['right']} of {n} (may lose {MOST_LOST})"),
        (needless <= MOST_NEEDLESS * n, f"not timid: flagged and right {a['flagged and right']} -> "
                                        f"{b['flagged and right']} (may rise by {MOST_NEEDLESS * n:.0f})")]
    gained = sum(rows[r["incident_id"]]["correct"] and not r["correct"] for r in before)
    lost = sum(r["correct"] and not rows[r["incident_id"]]["correct"] for r in before)
    off = "right though not on the shortlist"
    return all(ok for ok, _ in checks), [
        *(f"[{'pass' if ok else 'FAIL'}] {text}" for ok, text in checks),
        f"right on {gained} the other missed, missed {lost} the other had; a coin would be this uneven "
        f"{by_chance(gained, lost):.0%} of the time",
        f"{off}: {a[off]} -> {b[off]} of {sum(not r['truth_rank'] for r in after)}"]
