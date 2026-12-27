# IncidentPilot

An autonomous incident-response agent. It notices an incident from metrics, or receives an
alert, works out which commit caused it, estimates how many users are affected, posts a
structured Slack brief, and writes a resolution report — replacing the manual triage an on-call engineer would
otherwise assemble by hand from Grafana, `git log` and the runbook wiki.

Built on the Anthropic API (`claude-sonnet-5` by default) with tool use, RAG over a runbook corpus,
and git correlation. Ships with a 20-incident replay harness so the accuracy claim is a
measurement rather than an assertion.

---

## How it works

```
  detection                     correlation                  diagnosis                output
  ─────────                     ───────────                  ─────────                ──────
  metrics ─▶ detector ┐
  Alertmanager ───────┼─▶ one ─▶ git blast window ─┐
  Datadog, generic ───┘ incident + adaptive ranker │
                                                   ├─▶ Claude agent loop ─▶ Slack Block Kit brief
                     runbook RAG ──────────────────┤   (7 tools, reads       resolution report (md)
                     (BM25 + dense, RRF)           │    diffs, cites          structured JSON
                                                   │    runbooks)
                     impact model ─────────────────┘
                     (topology + traffic)
```

Each stage is independently testable:

| Stage | Module | What it does |
| --- | --- | --- |
| Detect | `detect.py` | Learns what is normal for every metric of every service, notices when it stops being, and works back to when it began |
| Ingest | `ingest.py`, `server.py` | Normalizes Alertmanager / Datadog / generic webhooks into one `Alert` shape |
| Group | `incidents.py`, `live.py` | One outage is one incident, however many alerts. Revises the verdict when the evidence changes, closes it when it ends |
| Correlate | `ranking.py`, `history.py`, `gitctx.py` | Pulls commits from the blast window and gives each a probability of being the cause, including one for "none of these" |
| Retrieve | `rag/` | Hybrid BM25 + dense retrieval over the runbook corpus, fused with Reciprocal Rank Fusion |
| Diagnose | `agent/` | Claude tool-use loop that reads diffs, queries topology, and commits to a verdict |
| Quantify | `impact.py` | Affected-user estimate with an uncertainty band, plus error-budget burn |
| Publish | `slack.py`, `report.py` | Block Kit brief and a markdown resolution report with the full investigation trace |
| Learn | `feedback.py` | A responder's correction moves the ranking weights; a false alarm makes that metric less jumpy |

### It notices by itself

There are no thresholds to set. Each metric of each service is compared with its own recent
past: its level, its daily rhythm, how much it wobbles, and how much one minute's wobble
carries into the next. Evidence has to pile up over several minutes, so a single odd sample
never pages anybody, and a small steady shift eventually does.

It then asks which start time best explains the samples, as a jump or as a slow climb, and
answers with a range. That matters for the next step: a commit is judged by when the trouble
*began*, not by when a line was crossed. Services that break together become one incident,
pointing at the one the others depend on.

Feed it by pushing samples or by pointing it at Prometheus (see *As a service*), or try it on
a file without starting anything:

```bash
python -m incidentpilot.cli watch samples.jsonl     # {"service", "metric", "value", "at"} per line
```

### The correlation ranker is a floor, not the answer

Every commit in the window gets a probability, and so does "no commit did this". The evidence:

| Evidence | How it is weighed |
| --- | --- |
| Timing | As much as the start time is known. A measured start counts in full; a time somebody typed into a report counts for about half, on a curve of how long bad commits in *this* repository took to be noticed. |
| Words | Words the alert shares with a commit, counted by how rare they are among the commits in this window. "goavro" says a lot; "commit" says nothing. |
| Reach | Whether it touches the alerting service, something it depends on, or shared code, compared with how many other commits here do too. Silent when there is no service map. |
| Area | Which parts of this repository get reverted more often than the rest. |
| Kind | Size, the risk class of the change, and whether it is only docs or tests. |

The weights are fitted on past reverts and blamed commits in six open-source repositories
(`eval/fit_ranker.py`), not typed in. The shortlist grows when it is unsure (5 to 12 commits),
and a nearly empty window is widened.

The ranker this replaced used four fixed weights, and is still here as a control:
`INCIDENTPILOT_RANKER=static`.

| Signal (static ranker) | Weight | What it measures |
| --- | --- | --- |
| `recency` | 0.30 | Exponential decay from alert onset. A commit that landed *after* the alert fired scores zero outright. |
| `ownership` | 0.34 | Fraction of changed files owned by the alerting service, its upstream dependencies, or a shared library |
| `keyword` | 0.21 | Overlap between alert text and the commit's subject, body and paths |
| `risk` | 0.15 | Risk class of the change (migration, config, dependency bump, timeout, concurrency…) plus churn |

Either way the ranker is the control arm for the agent. On the synthetic corpus the adaptive one
gets the right commit first **9 times in 20** (static: 7), and both put it in the **top 3 every
time**. The agent's job is the discrimination the ranker cannot do: reading the diff and asking
whether the mechanism in it actually produces *this* symptom in *this* service.

### The agent

A hand-written tool-use loop rather than the SDK tool runner, because the resolution
report needs the full tool transcript and the eval needs a hard per-incident turn
ceiling. It runs `claude-sonnet-5` by default with adaptive thinking, configurable effort, streamed
turns, and a prompt-cache breakpoint on the static system prompt.

Seven tools:

| Tool | Purpose |
| --- | --- |
| `get_commit_diff` | Read a candidate's diff — the primary evidence |
| `search_runbooks` | Hybrid retrieval over the runbook corpus |
| `list_commit_candidates` | Re-correlate with a wider window or from another service's perspective |
| `get_file_history` | Recent commits touching a path |
| `get_service_topology` | Dependencies, callers, blast radius, ownership |
| `estimate_user_impact` | Recompute impact with corrected parameters |
| `submit_diagnosis` | Terminal verdict, `strict: true` so the shape is guaranteed |

The agent is told the ranking is a heuristic that is *often wrong about which of the top
few is the real culprit*, and that a confident wrong answer costs the on-call engineer
more than an honest "I narrowed it to these two" — so `needs_human` is a first-class
outcome, not a failure mode.

---

## Quickstart

```bash
pip install -e ".[dev]"
```

Build the replay corpus (a synthetic 62-commit monorepo plus 20 incidents with known
ground truth):

```bash
python eval/build_fixture_repo.py
```

Run one incident end to end, without spending any tokens:

```bash
INCIDENTPILOT_REPO=eval/fixtures/repo python -m incidentpilot.cli replay examples/alertmanager-checkout-5xx.json --no-agent
```

With the agent:

```bash
export ANTHROPIC_API_KEY=sk-ant-...
INCIDENTPILOT_REPO=eval/fixtures/repo python -m incidentpilot.cli replay examples/alertmanager-checkout-5xx.json
```

Reports, structured JSON and the Slack payload land in `out/`.

Check resolved configuration at any time:

```bash
python -m incidentpilot.cli doctor
```

### As a service

```bash
docker compose up --build
```

```bash
curl -X POST localhost:8080/alerts \
  -H 'Content-Type: application/json' \
  -H "Authorization: Bearer $INCIDENTPILOT_WEBHOOK_TOKEN" \
  -d @examples/alertmanager-checkout-5xx.json
```

The webhook validates, normalizes and returns `202` immediately, then diagnoses in a
background task — Alertmanager retries anything that does not answer fast.

| Endpoint | What it does |
| --- | --- |
| `POST /alerts` | Alertmanager, Datadog or generic webhooks. Alerts from one outage join one incident; resolved ones close it. |
| `POST /telemetry` | `{"samples": [{"service", "metric", "value", "at"}]}`, at most 20,000 at a time. The detector opens incidents itself. |
| `GET /incidents` | Every incident with its timeline and current verdict |
| `GET /incidents/{id}` | The resolution report |
| `POST /incidents/{id}/feedback` | `{"verdict": "confirmed" \| "wrong" \| "false_alarm", "sha": "..."}` |
| `GET /readyz` | Resolved config, corpus size, series watched, whether the agent is on |

To pull metrics instead of pushing them, set `INCIDENTPILOT_PROMETHEUS` and copy
`data/queries.example.json` to `data/queries.json`. It reads a week of history on start, so it
knows what normal looks like from the first minute.

A verdict is revised at most twice, and only when something material changes: the source moves,
the severity rises, or the start time shifts. What the detector may spend on the agent without
being asked is capped per hour. Feedback is bounded too: no weight can move more than half its
shipped size, and false alarms can only ever make a metric ask for four times the evidence.
Incidents and what was learned from them live in `data/incidents.json`; one process per file.

### The demo

```bash
incidentpilot demo
```

This opens a page at `http://127.0.0.1:8765/demo` built for walking someone through a
run: pick an incident, press **Run investigation**, and watch the ranker's shortlist
fill a board while the agent reads diffs, rules each commit out or in, and lands on a
verdict with the impact estimate, the Slack brief and the resolution report. The known
answer is checked against the verdict at the end.

The incidents are seven real regressions from the real-world suite, in moby, grafana,
prometheus and golang/go. Each was reverted upstream, and the revert names the commit it
undid, so the known answer comes from the maintainers, not from us. The ranker alone puts
the culprit first on one of them; on the others it sits anywhere from second to eleventh. These repositories have no service map, so the page shows
the repository and the suspect count instead of a made-up users-affected figure. Live runs
and recording need the local clones (`py -3.13 eval/realworld/build.py`); replays don't.

**Replay** is the default. It plays back a recorded run with its original timing, so it
needs no key, network or spend, and the page says when and with which model it was
recorded.

The replays that ship are **stand-ins**, built by `eval/demo_standins.py` with no API key.
Everything in them ran for real — the shortlist, the ranking, every diff and file history
the agent reads — except the model: its reasoning and choices are scripted, written knowing
the answer. They show what an investigation looks like, not how well the agent does, and
the page says so on the replay chip, the run footer, the Slack brief and the known-answer
box, which reads "Scripted" instead of claiming a match. To replace them with real runs
(about $0.05 per incident):

```bash
export ANTHROPIC_API_KEY=sk-ant-...
incidentpilot demo-record            # all seven, or name ids: demo-record RW-moby-03 RW-go-05
```

**Live** runs Claude for real and is enabled when `ANTHROPIC_API_KEY` is set in the
terminal that started the demo.

**Watch**, at `/demo/watch`, shows the part before the alert. Nine services run normally on a
simulated clock, you press **Break it**, and the page shows how long the system takes to notice
without being told, next to a fixed 5% rule; when it thinks the trouble began; and which commits
it suspects. Then the known answer, whether or not it was right. The metrics are simulated and
the page says so. The detector, the grouping and the ranker are the real ones, and no model is
called.

Replay speed is 1×, 2×, 4× or Instant (skip straight to the result). Deep links set
everything up front, handy for a screen share:

```
/demo?incident=RW-moby-03&mode=replay&speed=2&autorun=1
/demo?incident=RW-go-05&speed=0&autorun=1&tab=report    # tab=slack|report
/demo/watch?fault=inventory&speed=1                      # inventory|cart|payments|provider
```

---

## The eval

Three suites, scored and reported separately so an easy one can never mask a hard one.

| Suite | What it is | Right answer |
| --- | --- | --- |
| `synthetic` | 20 scripted outages in a synthetic monorepo | the one guilty commit |
| `negatives` | 8 alerts where no commit is to blame | **name no commit** |
| `realworld` | 15 regressions mined from revert commits in golang/go, moby, prometheus and grafana | the commit its developers reverted |

```bash
python eval/run_eval.py --mode heuristic --suite all     # free, deterministic control arm
python eval/run_eval.py --mode agent --suite realworld   # needs an API key
python eval/run_eval.py --mode both --suite negatives
```

Every replay is pinned to the moment the alert fired: the agent sees the repository as it
stood then, and commits are dated by when they landed on the main line, not when they were
written. Without that, a real repository's later history hands over the answer — the revert
that names the guilty commit is sitting right there.

### Synthetic

`eval/build_fixture_repo.py` builds a real git repository — nine services, shared libraries,
deploy manifests and SQL migrations, 62 commits across three weeks — in which 20 commits are
incident causes. It is built to be hard in the ways triage is hard: decoys land closer to the
alert and inside the alerting service; five causes are outside the alerting service entirely
(a shared HTTP client, a shared cache namespace, a serialization default, another team's
migration, a lockfile-only dependency bump); and neighbouring incidents' commits overlap each
other's windows. It is now saturated — see *Current numbers*.

### Negative controls

Every synthetic incident has a guilty commit, so a tool that always blames *something* is
never penalised there. `eval/make_negatives.py` adds eight alerts with an external cause — a
provider outage, an expired certificate, a traffic spike, a database failover, an exhausted
email quota, a full disk, an availability-zone fault, a malformed supplier feed. Each window
is chosen by rule: the one with the most commits in which nothing the alerting service
depends on changed, so there is plenty to wrongly blame and the label can be defended.

### Real-world regressions

`eval/realworld/build.py` mines revert commits (`This reverts commit <sha>`) from seven
public repositories. The revert's stated reason, scrubbed of anything identifying, becomes
the alert; the reverted commit is the answer. Its rules — fixed in the file, applied
newest-first, with every drop counted in `eval/realworld/FUNNEL.md` — were shaped by reading
the alerts of early builds against their answers and finding leaks: bulleted revert titles,
squash-merge commit lists passing as reasons, Gerrit change numbers, sign-off lines. Each
became a rule and a regression test; the full list is in `eval/HILLCLIMB.md`.

The rules are strict, so few pairs survive — most reverts never say why, and most that do
restate the change. golang/go contributes 10 of the 15, because Gerrit's revert template
records a "Reason for revert:"; etcd, containerd and consul contribute none. That skews the
suite towards build and compiler regressions, so read it as *regression attribution in real
codebases*, not as replayed production incidents.

Scored metrics:

| Metric | Meaning |
| --- | --- |
| `top1` | The verdict names the ground-truth commit (for a negative: names none). **The headline number.** |
| `top3` | Ground truth is in the ranker's top 3 |
| `recall` | Ground truth appears anywhere on the ranker's shortlist — the ceiling for an agent that never widens its search |
| `MRR` | Mean reciprocal rank of ground truth |

It also reports **calibration**, because being wrong confidently is a worse failure than
being wrong loudly. Three numbers, and they have to be read together:

- `unflagged_and_wrong` — wrong verdicts the system stood behind. The dangerous error.
- `flagged_and_correct` — right verdicts escalated anyway. The cost, and the reason
  `unflagged_and_wrong` cannot be gamed by flagging everything.
- `discrimination_gap_pp` — accuracy among verdicts the system stood behind, minus
  accuracy among those it escalated. **At or below zero, the confidence number is
  worthless** no matter how the other two look.

### Why the heuristic arm always defers

The ranker never claims more than 0.45 confidence and flags every verdict for review. That is
not timidity, it is a measurement, made on the static ranker. The adaptive one produces real
probabilities, but whether 60% means right six times in ten has not been checked on enough
incidents, so the cap stays. Two earlier confidence formulas were tried — one keyed on
absolute score, one on the leader-to-runner-up margin — and both were uncalibrated; the
margin version was measurably *worse* (wrong-and-unflagged went 9 → 12, and the confidence
bands inverted, with sub-0.70 verdicts scoring 42.9% against 30.8% above).

The cause is in the data. Across the corpus the margin is **0.061 when the ranker is right
and 0.053 when it is wrong** — the distributions overlap almost entirely, so no monotone
function of (score, margin) can separate them. Deciding between two plausible commits
requires knowing what their diffs *do*, and the ranker only ever sees commit metadata.

So the baseline's honest job is: generate candidates at 100% top-3 recall, and defer.
Discriminating is what the agent is for — and whether it actually does is exactly what
`discrimination_gap_pp` on the agent arm will show.

Results are written to `eval/results/` as JSON plus a markdown summary, with per-incident
rows and token cost.

### Current numbers

**Synthetic**

| Arm | top-1 | top-3 | recall | MRR | wrong & unflagged | cost |
| --- | --- | --- | --- | --- | --- | --- |
| ranker, static | 7/20 (35%) | 20/20 | 20/20 | 0.608 | 0 — defers on all 20 | $0.00 |
| ranker, adaptive (default) | 9/20 (45%) | 20/20 | 20/20 | 0.658 | 0 — defers on all 20 | $0.00 |
| agent, `claude-opus-5` | 18/20 (90%) | 20/20 | 20/20 | 0.608 | 1 | $3.00 |
| agent, `claude-sonnet-5` (default) | **20/20 on both of 2 runs** | 20/20 | 20/20 | 0.608 | 0 | $0.90/run |

**Negative controls**

| Arm | named no commit | blamed an innocent commit, flagged | blamed one confidently |
| --- | --- | --- | --- |
| ranker, static | 0/8 | 8 | 0 |
| ranker, adaptive (default) | 7/8 | 1 | 0 |
| agent, `claude-sonnet-5` | *not yet measured* | | |

Eight alerts from one synthetic repository is a small sample, and an easy one: in most of these
windows nothing the service depends on had changed at all.

**Real-world regressions**

| Arm | top-1 | top-3 | recall | MRR |
| --- | --- | --- | --- | --- |
| ranker, static | 3/15 (20%) | 5/15 | 10/15 | 0.297 |
| ranker, adaptive (default) | 3/15 (20%) | 5/15 | 11/15 | 0.306 |
| agent, `claude-sonnet-5` | *not yet measured* | | | |

**On these 15 the adaptive ranker is no better than the static one.** It gains some and loses some
(on RW-prometheus-01 the culprit drops from first to sixth). The guilty commit misses the
shortlist in 4 of 15 incidents; windows hold 14 to 154 real commits. The agent can reach those
only by widening the search itself.

Fifteen is too few to tell two rankers apart, so they were also compared on golang/go reverts
nobody had looked at. The weights were fitted on the other six repositories, and this was run once:

| 220 held-out golang/go reverts | top-1 | top-3 | top-12 | MRR |
| --- | --- | --- | --- | --- |
| ranker, static | 11.8% | 27.3% | 70.0% | 0.257 |
| ranker, adaptive | **26.4%** | **41.4%** | **74.1%** | **0.382** |

The gain in MRR is +0.124 (95% interval +0.073 to +0.175). On the 36 of them that also pass the
stricter rules of the suite above it is +0.096, with an interval that includes zero (−0.044 to
+0.235).

**The agent runs above used the static ranker's shortlists.** The agent has not been measured with
the adaptive one. Set `INCIDENTPILOT_RANKER=static` to reproduce them.

**Detection** (`python eval/detection_eval.py`, simulated metrics)

| 240 faults, 48 healthy service-weeks | caught | median delay | false alarms per service per week |
| --- | --- | --- | --- |
| the detector | 240/240 | 3 min | 0.54 |
| a threshold per metric per service, set from a clean week | 206/240 | 5 min | 0.04 |
| one threshold per metric (5% errors, 1 s p99) | 53/240 | 5 min | 1.56 |

Slow faults take it longer: 16 minutes for ones that build up over 20 minutes to two hours. The
true start was inside the range it gave on 239 of 240. It costs more false alarms than careful
hand-set thresholds, about one per service every two weeks. All of this is on made-up telemetry
with faults of 2.5× or more, so it measures the method, not how it would do on your traffic.

With the metrics broken at the moment of each synthetic incident and no alert text at all, it
noticed all 20, named the right service on all 20, and had the culprit in the top 3 on all 20,
first on 6.

The ranker arms are deterministic and reproducible. The Opus 5 run predates two changes
and should be read with both in mind: it scored the original INC-20, whose labelled cause
could not produce its own symptom (the agent was marked wrong for tracing the real one, and
the fixture has since been fixed), and it ran before conversation-history caching, when 44%
of the bill was re-sending uncached history.

The Sonnet 5 result is two independent runs of all 20 incidents, identical both times:
median 29 seconds per incident, slowest 157s (INC-07, a dependency bump visible only in a
lockfile, which it answered correctly but flagged for review at 62% confidence), 72% of
input served from cache with no follow-up request missing it.

**A perfect score means this benchmark is saturated.** It can no longer tell a better
agent from a worse one on accuracy, so accuracy work needs a harder benchmark — see
`eval/HILLCLIMB.md`. Two things make it easier than it looks: every incident has exactly
one guilty commit, and INC-20's symptom was rewritten after a model run exposed that its
original label was inconsistent, and the rewrite points quite directly at the cause.

---

## Configuration

All configuration is environment-driven. See `.env.example`.

| Variable | Default | Notes |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` | — | Unset means heuristic-only mode. Everything still runs. |
| `INCIDENTPILOT_MODEL` | `claude-sonnet-5` | 40% of Opus 5's per-token price. Set `claude-opus-5` to reproduce the 18/20 result. |
| `INCIDENTPILOT_EFFORT` | `high` | `low`–`max` |
| `INCIDENTPILOT_MAX_TURNS` | `14` | Turn ceiling per incident; exceeding it falls back to the heuristic and flags for review |
| `INCIDENTPILOT_REPO` | fixture repo | Repository under investigation. Read-only. |
| `INCIDENTPILOT_LOOKBACK_HOURS` | `72` | Correlation window. Widened up to two weeks when nearly empty. |
| `INCIDENTPILOT_RANKER` | `adaptive` | `static` for the old fixed weights, which the published agent runs used |
| `INCIDENTPILOT_PROMETHEUS` | — | Base URL to pull metrics from |
| `INCIDENTPILOT_QUERIES` | `data/queries.json` | Metric name → PromQL, one series per `service` label |
| `INCIDENTPILOT_AGENT_RUNS_PER_HOUR` | `20` | Cap on agent runs for the running service; past it, the ranker answers alone |
| `INCIDENTPILOT_STATE` | `data/incidents.json` | Open and past incidents, and what feedback taught it |
| `VOYAGE_API_KEY` | — | Enables Voyage embeddings; otherwise a deterministic hashed-TF-IDF backend is used |
| `SLACK_BOT_TOKEN` | — | |
| `INCIDENTPILOT_SLACK_POST` | `0` | **Posting requires both this and a token.** |
| `INCIDENTPILOT_WEBHOOK_TOKEN` | — | Bearer token for `/alerts`, `/telemetry`, `/incidents` and feedback; unset disables auth |

### Slack posting is off by default

The brief is *always* written to `out/<incident_id>.slack.json` as the exact Block Kit
payload that would be sent, so it can be reviewed or pasted into Block Kit Builder
without touching a workspace. Delivery requires explicitly setting
`INCIDENTPILOT_SLACK_POST=1` **and** providing a token. Neither alone is enough.

### Retrieval runs offline

The default embedding backend is a deterministic feature-hashing projection over
unigrams and bigrams — no network, no model download, stable across runs. It is not a
semantic model; it captures lexical overlap, which combined with BM25 through RRF is
enough for runbook retrieval. Set `VOYAGE_API_KEY` to swap in real dense embeddings. The
eval is reproducible on a laptop and in CI either way.

---

## Tests

```bash
pytest
```

They cover payload normalization across three providers, the detector (jumps, slow climbs,
spikes that must not page, gaps, recovery), incident grouping and re-diagnosis, feedback bounds,
the HTTP endpoints end to end, impact-model monotonicity and calibration, commit ranking invariants (including that a commit landing
after the alert can never score), retrieval quality against known-correct runbooks, the
agent loop driven by a fake client (verdict path, nudge-on-no-tool-call, turn-budget
exhaustion, refusal handling, beta-fallback degradation), Block Kit validity, and
dry-run enforcement.

One test asserts that ground truth is retrieved for all 20 incidents — the agent's
ceiling. If that ever regresses, the ranker broke, not the model.

---

## Design notes

**Why a manual loop rather than the SDK tool runner.** The report needs the full tool
transcript with per-call timings, and the eval needs a hard turn ceiling so one
pathological incident cannot spend the whole budget. The tool runner's hooks could cover
approval gating, but not these two together, cleanly.

**Why the system prompt has no incident data in it.** Tools render before `system`, which
renders before `messages`. Keeping the system prompt byte-stable and putting everything
incident-specific in the first user turn means a batch of incidents reads the cache
instead of re-paying for the prefix. A test asserts the system prompt contains no
volatile content.

**Why the impact model is arithmetic rather than a model call.** The number gets quoted
in a Slack brief that a human acts on, so the method has to be inspectable. Every
estimate ships with the formula that produced it, including the
`P(user hit) = 1-(1-delta)^n` step and the downstream propagation factor.

**Why the eval has a free control arm.** Without the heuristic baseline, "the agent got N
right" is unfalsifiable — it could be the ranker doing the work. Running both arms over
the same corpus separates retrieval from discrimination.

---

## Layout

```
src/incidentpilot/
  config.py        env-driven configuration
  models.py        domain objects (Alert, CommitCandidate, Diagnosis, ImpactEstimate…)
  ingest.py        provider payload normalization
  detect.py        learns normal per metric, notices changes, dates them, groups services
  live.py          ties detection, incidents and diagnosis together; Prometheus polling
  incidents.py     one incident per outage: joining, revising, closing, remembering
  feedback.py      bounded learning from what responders say
  gitctx.py        blast-window collection, git access, the static ranker
  history.py       what a repository's own reverts say about it
  ranking.py       the adaptive ranker (weights in ranker_weights.json)
  simulate.py      made-up telemetry for the detection eval and the watch page
  rag/             chunking, embeddings, SQLite hybrid retriever
  agent/           prompts, tool definitions + dispatch, the loop
  impact.py        affected-user and error-budget estimation
  slack.py         Block Kit brief, dry-run by default
  report.py        markdown resolution report
  pipeline.py      orchestration
  server.py        FastAPI service: alerts and metrics in, incidents out
  demo/            the /demo and /demo/watch pages: scenarios, live runs, replays, the watch
  cli.py           index / search / replay / watch / serve / doctor / demo / demo-record
eval/
  scenarios.py           the corpus: baseline tree + 20 incidents with decoys
  build_fixture_repo.py  materializes it as a real git repo
  make_runbooks.py       generates the runbook corpus
  run_eval.py            scores both arms
  fit_ranker.py          fits the ranker's weights and runs the golang/go comparison (needs numpy)
  detection_eval.py      scores the detector on simulated telemetry
runbooks/          12 runbooks
data/topology.json service graph, traffic volumes, SLO
examples/          sample webhook payloads
```

---

## Repo setup

After a fresh clone, set the commit identity for this repo and enable the hook:

```bash
git config user.name  "Your Name"
git config user.email "you@example.com"
git config core.hooksPath .githooks
```

`.githooks/pre-commit` then refuses any commit whose resolved author or committer does not
match this repo's configured `user.email`. Repo-local config alone is not enough:
`GIT_AUTHOR_EMAIL` and `GIT_COMMITTER_EMAIL` environment variables silently override it,
and IDEs, CI and agent tooling set them.
