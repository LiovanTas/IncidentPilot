# Roadmap: from static to dynamic detection

Written 2026-12-27, before any of the work below was started or measured. Targets are fixed
here first so a result can miss them. Outcomes are filled in at the end of each phase.

## What is static today

| Where | What it does now | Why that is a problem |
| --- | --- | --- |
| Detection | None. It waits for a webhook from another tool. | It can only be as good as somebody's hand-set threshold, and it believes whatever start time the alert claims. |
| Signal weights | `0.30 / 0.34 / 0.21 / 0.15`, typed by hand | Same for a pager alert with exact timing and a vague bug report. |
| Recency | Fixed 8-hour decay | In real repositories bad commits are often noticed a day later. By then the score is near zero. |
| Risk | Ten regexes, same for every repo | A repository's own history of reverts says which areas break. It is never read. |
| Keywords | Every matching word counts the same | "commit" and "issues" score like "goavro". On RW-moby-01 the top suspect is *Update AUTHORS*. |
| Ownership | Needs a hand-written service map | On real repositories there is none, so the heaviest signal is always zero. |
| Shortlist | Always up to 12, no notion of "none of these" | Blames an innocent commit on 8 of 8 negative controls. |
| Incidents | Each alert handled alone, once | Five alerts from one outage make five investigations. New evidence never changes a verdict. |
| Learning | None | Being told it was wrong changes nothing. |

Baseline, ranker only: synthetic 7/20, real-world 3/15 (recall 10/15, MRR 0.297), negatives 0/8.

## Phase 1: Detect incidents itself

- [x] Watch metrics directly, pushed to `POST /telemetry` or polled from Prometheus.
- [x] Learn each series' normal level, trend and noise from its own recent past. No thresholds
      to configure.
- [x] Estimate when the problem *began*, with a range, rather than when it crossed a line.
- [x] Group services that break together and point at the one furthest upstream.

**Measured by** `eval/detection_eval.py`: simulated telemetry, sudden and slow faults, compared
with fixed thresholds. **Targets:** at least 95% of faults caught, median delay 3 minutes or
less, no more than 1 false alarm per service per week, median onset error 2 minutes or less.

**Outcome:** all four targets met, on the second scoring.

| | Target | Result |
| --- | --- | --- |
| Faults caught | ≥ 95% | 240 of 240 |
| Median delay | ≤ 3 min | 3 min (sudden 3, slow 16) |
| False alarms per service per week | ≤ 1 | 0.54 |
| Median onset error | ≤ 2 min | 0 min (sudden 0, slow 3) |

The first scoring missed the delay target: 4 minutes, with 0.62 false alarms. Building the live
layer then turned up bugs in how it handled its first day and a step down in a metric. After those
were fixed it was scored once more, on simulated worlds nothing had been near. Four minutes to three
is about as much as a different set of worlds could move it, so read the delay as "3 to 4".

A hand-set threshold for every single series raises fewer false alarms (0.04) but misses 34 of the
240 and takes 5 minutes. Everything here is simulated, with faults of 2.5x or more.

## Phase 2: Rank by evidence, not constants

- [x] Output a probability for each suspect, including one for "no commit did this".
- [x] Rare words count more than common ones, judged against the commits in this window.
- [x] Trust timing in proportion to how well the start time is known.
- [x] Fit the weights on past reverts instead of typing them.
- [x] Size the shortlist by how sure it is, and widen the window when it is nearly empty.

**Measured by** a held-out set: older golang/go reverts beyond the ten already used, which nobody
has looked at. The weights are fitted on other repositories, never on Go. **Targets:** beats the
static ranker on held-out MRR and recall; synthetic recall stays 20/20.

**Outcome:** both targets met; the published real-world suite barely moved.

| | Static | Adaptive |
| --- | --- | --- |
| Held-out Go, 220 reverts: MRR | 0.257 | 0.382 (+0.124, 95% +0.073 to +0.175) |
| Held-out Go: on a 12-commit shortlist | 70.0% | 74.1% |
| Held-out Go: ranked first | 11.8% | 26.4% |
| Synthetic: recall, first | 20/20, 7/20 | 20/20, 9/20 |
| Negative controls: blamed nobody | 0/8 | 7/8 |
| Real-world suite: first, recall, MRR | 3/15, 10/15, 0.297 | 3/15, 11/15, 0.306 |

On the 36 held-out reverts that pass the real-world suite's stricter rules, the gain is +0.096 and
its interval includes zero. The first version of this ranker gained nothing at all (+0.007): it
judged timing by the wrong curve and had almost no examples with words in them.

## Phase 3: Learn from the repository and the responder

- [x] Read the repository's own revert history: which areas break, and how long it takes to notice.
- [x] `POST /incidents/{id}/feedback`: confirm, correct, or mark a false alarm.
- [x] A correction moves the weights. A false alarm makes that series less jumpy. Both are bounded,
      so one bad click cannot wreck it.

**Outcome:** built and tested, but its effect is unmeasured. The revert history is part of the
Phase 2 results. Feedback has only ever been given by tests, so there is no evidence yet that it
makes later rankings better, only that it cannot make them much worse: a weight moves at most half
its shipped size, and a false alarm raises the bar for a metric to at most four times normal.

## Phase 4: Incidents that stay alive

- [x] Related alerts join one incident instead of opening five.
- [x] A verdict is revised when evidence changes materially, with a cap so it cannot loop or
      overspend.
- [x] Resolved alerts close the incident. Today a resolved alert inside a mixed Alertmanager
      payload is treated as a new one, which is a bug.

**Outcome:** built. A failure that spreads is one incident, and the service it points at was
the right one on 48 of 48 simulated outages. A verdict is revised at most twice, no sooner than two
minutes after the last. The Alertmanager bug is fixed.

## Phase 5: Show it

- [x] A live monitor page in the demo: services running normally, a fault injected on demand, the
      system noticing by itself and ranking the suspects. Telemetry is simulated and says so.
- [x] Rebuild the demo replays on the new ranker.

**Outcome:** `/demo/watch`, and seven rebuilt replays. The replays are still scripted stand-ins, not
agent runs. One more number came out of this phase: with metrics broken at the moment of each of the
20 synthetic incidents and no alert text, the system noticed all 20 and had the culprit in the top 3
on all 20, first on 6.

## Later: needs an API key and a budget

Not built here, because each one changes what the agent does and can only be judged by paid runs.

- Run the agent on the real-world and negative suites. **It has never been run on either**, and that
  is the biggest gap in the project. It has not been run with the new ranker on any suite.
  *Update, 2026-12-28: run once on each, with the new ranker. Negatives 8 of 8, real-world 5 of 15
  against the ranker's 3.*
- Let the agent query metric history as a tool.
- Spend turns in proportion to uncertainty instead of a fixed 14.
- Verdicts that name two commits which only break together.
- Match alerts against the contents of diffs, not only commit messages and paths. Fitting that needs
  file contents for several hundred past reverts, a large download.
