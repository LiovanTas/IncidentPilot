# IncidentPilot

An autonomous incident-response agent. It notices an incident from your telemetry, or receives an
alert, compares metrics, logs, traces and deploys from before and after it began, works out which
service broke and what caused it, estimates how many users are affected, and hands the on-call
engineer a Slack brief and a report in which every claim can be checked.

Built on the Anthropic API (`claude-sonnet-5` by default) with tool use, and statistics that work
without any model. It runs as one process with a SQLite file, on whatever telemetry you already have:
OpenTelemetry, Prometheus, Loki, or plain JSON.

It is the investigation layer, not a monitoring platform. There are no dashboards, no agents to
install on hosts, and one process handles one team's traffic (see *Limits*).

---

## How it works

```
  telemetry in                 before any model                   investigation             out
  ────────────                 ────────────────                   ─────────────             ───
  metrics ─┐                   detector ─▶ one incident ─┐
  logs ────┼─▶ SQLite store ─▶ what changed since then   │
  traces ──┤                   which service broke       ├─▶ Claude: hypotheses,  ─▶ Slack brief, report
  deploys, │                   which deploy made it worse│   tested with 17 tools,   PagerDuty
  flags ───┘                   which commits it carried  │   verdict checked         postmortem draft
  alerts ──────────────────────────────────────────────▶─┘   against its sources     revert PR (if approved)
```

Each stage is independently testable:

| Stage | Module | What it does |
| --- | --- | --- |
| Detect | `detect.py` | Learns what is normal for every metric of every service, notices when it stops being, and works back to when it began |
| Collect | `otlp.py`, `store.py`, `logs.py`, `traces.py` | Takes OpenTelemetry, Prometheus, Loki and JSON. Groups log lines into patterns, traces into per-call timings, and keeps both in SQLite with retention |
| Changes | `changes.py`, `deploys.py` | Deploys, flags, config, infrastructure and scaling from GitHub, Argo CD, LaunchDarkly and Kubernetes. Works out which commits each deploy carried |
| Burn | `slo.py` | Error-budget alerts over three pairs of windows, 5 min/1 h to 6 h/3 days |
| Locate | `rca.py`, `investigate.py` | Compares every service with its own past and gives each a probability of being where it started |
| Code | `stacktrace.py` | From a stack trace to the file, the line, and the commit that last changed it |
| Ingest | `ingest.py`, `server.py` | Normalizes Alertmanager / Datadog / generic webhooks into one `Alert` shape |
| Group | `incidents.py`, `live.py` | One outage is one incident, however many alerts. Revises the verdict when the evidence changes, closes it when it ends |
| Correlate | `ranking.py`, `history.py`, `gitctx.py` | Pulls commits from the blast window and gives each a probability of being the cause, including one for "none of these" |
| Retrieve | `rag/` | Hybrid BM25 + dense retrieval over the runbook corpus, fused with Reciprocal Rank Fusion |
| Diagnose | `agent/` | Claude tool-use loop that tests hypotheses against telemetry and diffs. Its verdict is checked before it is accepted |
| Quantify | `impact.py` | Affected-user estimate with an uncertainty band, plus error-budget burn |
| Publish | `slack.py`, `report.py` | Block Kit brief and a markdown resolution report with the full investigation trace |
| Respond | `paging.py`, `postmortem.py`, `remediate.py` | PagerDuty, reminders, a postmortem draft, and a revert pull request a person has to approve |
| Learn | `feedback.py`, `memory.py` | A responder's correction moves the ranking weights and is recalled when something similar happens; a false alarm makes that metric less jumpy |
| Itself | `selfmetrics.py`, `redact.py` | Its own Prometheus metrics, an audit log, and secrets removed from everything that is stored, sent or written |

### It notices by itself

There are no thresholds to set. Each metric of each service is compared with its own recent
past: its level, its daily rhythm, how much it wobbles, and how much one minute's wobble
carries into the next. Evidence has to pile up over several minutes, so a single odd sample
never pages anybody, and a small steady shift eventually does.

It then asks which start time best explains the samples, as a jump or as a slow climb, and
answers with a range. That matters for the next step: a commit is judged by when the trouble
*began*, not by when a line was crossed. Services that break together become one incident,
pointing at the one the others depend on. Who depends on whom is read from traces, and from
`data/topology.json` if somebody wrote it down.

A crashed service sends no bad numbers, it sends none, so a service that reported steadily and went
quiet is an incident too. When most of them go quiet at once it is the collector that broke, and it
says that in its log instead of paging.

Feed it by pushing samples or by pointing it at Prometheus (see *As a service*), or try it on
a file without starting anything:

```bash
python -m incidentpilot.cli watch samples.jsonl     # {"service", "metric", "value", "at"} per line
```

### It works out where it started, not only when

When one service fails, everything that calls it looks broken too. So before any model is asked,
every service is compared with its own last hour, on everything there is about it:

- **Metrics**, by how far each moved in units of its own wobble. Names are read for what they measure.
- **Logs**, by pattern: what was never seen before, what is surging, what fell silent. An error a
  service only passes on ("the response was a 500") counts against whatever it called, not against it.
- **Traces**, split into time spent inside a service and time spent on the way to it, which is how a
  sick network is told from a sick service. The service map comes from the calls that were seen.
- **Changes**. A commit counts from when it was *deployed*, not when it merged, and one still waiting
  to ship is not a suspect. Each recent deploy is judged by whether its service got worse after it.

A small model turns that into a probability per service. Its weights are fitted on real failures
injected into real systems (*The eval*, below), and it needs no thresholds and no service map.
Without an API key this is also the whole answer: a cause (code, flag, config, traffic, capacity…),
where it started, and the evidence, always marked for a person to confirm.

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

Without telemetry it has seven tools: `get_commit_diff`, `search_runbooks`, `list_commit_candidates`,
`get_file_history`, `get_service_topology`, `estimate_user_impact` and `submit_diagnosis`. This is the
agent the numbers under *The eval* are for.

With `INCIDENTPILOT_CHECK_VERDICTS=1` that agent also gets `search_commits`, over everything that landed
and not only the shortlist, and its verdicts have to be earned (`agent/checks.py`). On real reverts its
confident mistakes had mostly rested on a single diff, and it rarely looked past the shortlist. So one that
blames a commit it did not read, rests on fewer than five diffs, or gives up without searching the window is
handed back, twice at most. One that is sure of itself then goes to a second reader, who gets the same diffs
in no particular order and is not told the answer, the ranking or that anybody has looked before. If that
reader does not land on the same commit, the verdict goes out as a lead for a person to check, with both
views in it. **This is off by default because it has not been measured yet**: the comparison and the rule
for switching it on are in `eval/checked.py`, written before either version has run on the incidents it uses.

With telemetry it becomes an investigator, with `search_commits` and nine more:

| Tool | Purpose |
| --- | --- |
| `query_metrics` | A service's metrics before and after, or one of them minute by minute |
| `compare_logs`, `search_logs` | Patterns that are new, surging or silent; or the lines themselves |
| `get_service_calls`, `get_traces` | Calls in and out, how long they took and where; whole failed or slow requests |
| `list_changes`, `check_deploy` | Everything that was changed; whether a deploy made things worse, and which commits it carried |
| `find_similar_incidents` | Past incidents like this one, and what people found the cause to be |
| `read_file_at_commit` | A file as it stood then |

Its verdict lists every hypothesis with what supported or refuted it, can name any kind of cause, and
can be inconclusive. **It is checked before it is accepted.** Every claim has to quote a tool result,
and the quote has to be there; commits and changes have to exist and come before the trouble, and a
commit's diff has to have been read before it is blamed. A verdict that fails is handed back twice, and
after that quotes and changes that could not be verified are removed, the confidence is capped and a
person is asked to look.

Telemetry is untrusted: anyone who can send your application a request can write in its logs. All of
it reaches the model as quoted data, with secrets removed. The agent has no tool with any effect, and
the only command a verdict may suggest is a plain `git revert`, `kubectl rollout undo`,
`helm rollback` or `argocd app rollback`.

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
| `POST /v1/traces`, `/v1/logs`, `/v1/metrics` | OpenTelemetry, OTLP over HTTP, protobuf or JSON, gzip accepted |
| `POST /telemetry`, `/logs` | The same without OpenTelemetry: `{"samples": [{"service", "metric", "value", "at"}]}`, `{"logs": [{"service", "message", "at", "level", "trace_id"}]}`, at most 20,000 at a time |
| `POST /changes` | GitHub deployments and releases (signature checked), Argo CD, LaunchDarkly, Kubernetes events, or `{"kind", "service", "title", "at", "sha"}` |
| `POST /alerts` | Alertmanager, Datadog or generic webhooks. Alerts from one outage join one incident; resolved ones close it. |
| `POST /investigate` | `{"at": "..."}`: what changed around that moment. No alert, no incident, no model. |
| `GET /incidents`, `/incidents/{id}` | Every incident with its timeline and verdict; the full report of one |
| `POST /incidents/{id}/ack` | `{"by", "assignee"}`. Stops the reminders and acknowledges the page. |
| `POST /incidents/{id}/feedback` | `{"verdict": "confirmed" \| "wrong" \| "false_alarm", "sha", "note", "by"}` |
| `GET /incidents/{id}/postmortem` | A draft with the timeline, impact and evidence filled in, and what only the team knows left open |
| `GET`, `POST /incidents/{id}/remediation` | What could be reverted; and, with the approver's token and the proposal's id, a pull request that does it |
| `GET /metrics`, `/audit`, `/healthz`, `/readyz` | About itself |

To send OpenTelemetry straight from an SDK, set `OTEL_EXPORTER_OTLP_ENDPOINT` to its address and
`OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf`. Or add it to a Collector, beside whatever you use now:

```yaml
exporters:
  otlphttp/incidentpilot:
    endpoint: http://incidentpilot:8080
    headers: { Authorization: "Bearer ${env:INCIDENTPILOT_WEBHOOK_TOKEN}" }
```

To pull metrics instead of pushing them, set `INCIDENTPILOT_PROMETHEUS` and copy
`data/queries.example.json` to `data/queries.json`. It reads a week of history on start, so it
knows what normal looks like from the first minute. Logs can be pulled from Loki the same way
(`INCIDENTPILOT_LOKI`).

A verdict is revised at most twice, and only when something material changes: the source moves,
the severity rises, or the start time shifts. What the detector may spend on the agent without
being asked is capped per hour. Feedback is bounded too: no weight can move more than half its
shipped size, and false alarms can only ever make a metric ask for four times the evidence.
Incidents, what was learned from them and the audit log live in `data/incidents.db`, telemetry in
`data/telemetry.db`; one process per file.

**Paging.** An alert that reached it from Alertmanager or Datadog has already paged somebody, so
PagerDuty is only told about problems it noticed itself. With `INCIDENTPILOT_ESCALATE_AFTER=sev1=10`
an incident nobody acknowledged is brought up in Slack after 10 minutes, then 20, then 40, then never.

**Undoing a change.** The one thing it can do to anybody's system is open a pull request that reverts
a commit. It is off by default, takes its own token (whatever may send an alert should not be able to
push a branch), needs the id of the exact proposal being approved, and never merges. A revert that
conflicts is left to a person.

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

Five suites, scored and reported separately so an easy one can never mask a hard one.

| Suite | What it is | Right answer |
| --- | --- | --- |
| `rcaeval` | 735 faults injected into three running microservice systems, with their metrics, logs and traces | the service it was injected into |
| `synthetic` | 20 scripted outages in a synthetic monorepo | the one guilty commit |
| `negatives` | 8 alerts where no commit is to blame | **name no commit** |
| `realworld` | 15 regressions mined from revert commits in golang/go, moby, prometheus and grafana | the commit its developers reverted |
| `fresh` | 34 older golang/go regressions, kept unread to compare two versions of the agent once. Not run yet | the same |

```bash
python eval/run_eval.py --mode heuristic --suite all     # free, deterministic control arm
python eval/run_eval.py --mode agent --suite realworld   # needs an API key
python eval/run_eval.py --mode both --suite negatives
python eval/run_eval.py --mode compare --suite fresh --jobs 3    # the agent, with and without checks
```

Every replay is pinned to the moment the alert fired: the agent sees the repository as it
stood then, and commits are dated by when they landed on the main line, not when they were
written. Without that, a real repository's later history hands over the answer — the revert
that names the guilty commit is sitting right there.

### Real telemetry: RCAEval

[RCAEval](https://github.com/phamquiluan/RCAEval) (Pham et al., CC BY 4.0) is 735 recordings of a
real microservice system while something was broken in it on purpose: a starved CPU, a memory leak, a
full disk, a slow or lossy network, or a bug put into the code. The question is which service. There
are three systems. Online Boutique and Sock Shop were used to build and fit `rca.py`; **Train Ticket,
five times larger, was held out and scored once**, with the target written down beforehand
(`ROADMAP-2.md`).

```bash
bash eval/rcaeval/fetch.sh                  # 5.2 GB from Zenodo, checked against their checksums
python eval/rcaeval/score.py                # fitted on one development system, scored on the other
```

The published methods are all told the moment the fault was injected. In production nobody is, so
each score is also given with the start estimated from the telemetry, as the product has to.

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

The 15 have now been read closely, against the agent's answers, so they cannot judge changes made because of
them. `build.py --fresh` makes a second set from the golang/go reverts the cap of ten left out, by the same
rules and two more: a change undone together with another by the same person is skipped, since it has no single
answer (RW-go-07 and RW-go-10 above would both have been), and so is an alert that says nothing once
identifiers are scrubbed out. `eval/realworld/FRESH.md` has the counts.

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

**Finding the failing service** (no model involved; share of cases where it was named first / was in
the first three / the mean over the first one to five)

| Held-out Train Ticket | n | IncidentPilot | IncidentPilot, start time estimated | BARO, run here |
| --- | --- | --- | --- | --- |
| Resource and network faults, metrics only (RE1) | 125 | **0.94 / 0.98 / 0.97** | 0.90 / 0.96 / 0.95 | 0.56 / 0.81 / 0.78 |
| The same with logs and traces (RE2) | 90 | **0.87 / 0.99 / 0.96** | 0.83 / 0.96 / 0.93 | 0.67 / 0.82 / 0.80 |
| Bugs in the code (RE3) | 30 | 0.73 / 0.90 / 0.85 | 0.53 / 0.70 / 0.66 | 0.73 / 0.90 / 0.87 |

BARO is the strongest of the methods in RCAEval's paper. The copy here gives the paper's own numbers
for RE2 to two decimals, for every type of fault, and unlike this project it is given Train Ticket's
service name prefix to filter by. The best average in the paper on RE2 is BARO's multi-source
version, at 0.69 / 0.82 / 0.81. Packet loss is the hardest fault here: the right service is named first
in 6 cases of 15, and is in the first three in 14.

**On bugs in the code it is no better than BARO, and it was poor when it had to work out the start
itself.** On the development systems, wherever it was right with the true start and wrong with its own,
its own was off by nearly two minutes or more: few metrics move when the fault is in the code, and a
chance cluster of others outvoted the errors. Failures now count for more when dating an outage. That
dates 92% of the development cases to within a minute instead of 87%, and on Sock Shop's code faults,
with the service left out of the fit, takes the third column from 0.63 / 0.83 / 0.79 to
0.80 / 0.87 / 0.86. The table above is from before that change. Train Ticket has not been scored
again, because a second look would no longer be a held-out one.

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
| agent, `claude-sonnet-5` (default) | **8/8** | 0 | 0 |

Eight alerts from one synthetic repository is a small sample, and an easy one: in most of these
windows nothing the service depends on had changed at all, and most of the alerts all but state the
cause ("certificate has expired", "no space left on device"). The agent's is a single run on the
adaptive ranker's shortlists, $0.25 for all eight and 24 seconds in the middle case. It also named the
real cause every time. A tool that never blamed a commit would score 8/8 here too, so this only means
something next to the synthetic score.

**Real-world regressions**

| Arm | top-1 | top-3 | recall | MRR |
| --- | --- | --- | --- | --- |
| ranker, static | 3/15 (20%) | 5/15 | 10/15 | 0.297 |
| ranker, adaptive (default) | 3/15 (20%) | 5/15 | 11/15 | 0.306 |
| agent, `claude-sonnet-5` (default) | **5/15 (33%)** | 5/15 | 11/15 | 0.306 |

The last three columns are the ranker's shortlist, which the agent starts from. This is one run, on
2026-12-28: $1.05 in all, 40 seconds in the middle case.

**The agent adds a little here, and far less than the synthetic score suggests.** It kept all three
the ranker had first and found two more, from sixth and ninth place. That is too few to rule out luck. It
found none of the four whose culprit was missing from the shortlist.

**Its confidence is not to be trusted on incidents like these.** All six verdicts it flagged for review
were wrong, so the flag means something. But of the nine it stood behind, four were scored wrong too:
three at 72% to 82% confidence, and RW-go-07, where the label is at fault (below). It made no such
mistake on the synthetic suite.

Two things about the suite itself. The alerts are the reasons developers gave for a revert, and some say
almost nothing ("breaks the longtest builders for x/tools"). And at least one label is wrong: in RW-go-07
the agent blamed the change to package initialization order, which its developers reverted for causing
the problem less than a minute after the other, while the commit marked guilty only regenerated a file and was
removed along with it. It is still counted as a miss. These are also public repositories, so the model may
have seen some of the reverts in training.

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

**The agent's synthetic runs used the static ranker's shortlists.** On those incidents it has not been
measured with the adaptive one. Set `INCIDENTPILOT_RANKER=static` to reproduce them.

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

All configuration is environment-driven. The commands also read a `.env` file in the project folder,
which git ignores; variables already set in the terminal win. `.env.example` lists what can go in it:
copy only the lines you need, since some of its paths are for Docker.

| Variable | Default | Notes |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` | — | Unset means heuristic-only mode. Everything still runs. |
| `INCIDENTPILOT_MODEL` | `claude-sonnet-5` | 40% of Opus 5's per-token price. Set `claude-opus-5` to reproduce the 18/20 result. |
| `INCIDENTPILOT_EFFORT` | `high` | `low`–`max` |
| `INCIDENTPILOT_MAX_TURNS` | `14` | Turn ceiling per incident; exceeding it falls back to the heuristic and flags for review |
| `INCIDENTPILOT_CHECK_VERDICTS` | `0` | Without telemetry: hand back verdicts that rest on too little, and have a second reader confirm the sure ones. Roughly doubles the cost of an incident. |
| `INCIDENTPILOT_REPO` | fixture repo | Repository under investigation. Read-only. |
| `INCIDENTPILOT_LOOKBACK_HOURS` | `72` | Correlation window. Widened up to two weeks when nearly empty. |
| `INCIDENTPILOT_RANKER` | `adaptive` | `static` for the old fixed weights, which the published agent runs used |
| `INCIDENTPILOT_PROMETHEUS` | — | Base URL to pull metrics from |
| `INCIDENTPILOT_QUERIES` | `data/queries.json` | Metric name → PromQL, one series per `service` label |
| `INCIDENTPILOT_AGENT_RUNS_PER_HOUR` | `20` | Cap on agent runs for the running service; past it, the ranker answers alone |
| `INCIDENTPILOT_STATE` | `data/incidents.json` | Open and past incidents, what feedback taught it, and the audit log. Kept in a `.db` beside this path; a `.json` from an older version is moved over once. |
| `INCIDENTPILOT_TELEMETRY` | `data/telemetry.db` | Where telemetry is kept. Empty turns it off, and it is a commit ranker again. |
| `INCIDENTPILOT_RETENTION_DAYS`, `_RAW_RETENTION_DAYS` | `15`, `3` | Metrics, counts and changes; log lines and spans |
| `INCIDENTPILOT_LOKI`, `_LOKI_QUERY`, `_LOKI_LABEL` | —, `{service=~".+"}`, `service` | Pull logs from Loki |
| `INCIDENTPILOT_GITHUB_SECRET` | — | Checks the signature on GitHub's webhooks to `/changes` |
| `PAGERDUTY_ROUTING_KEY` | — | Events API v2 |
| `INCIDENTPILOT_ESCALATE_AFTER` | — | Minutes until a reminder, e.g. `sev1=10,sev2=30` |
| `INCIDENTPILOT_OPEN_PRS`, `INCIDENTPILOT_APPROVER_TOKEN`, `GITHUB_TOKEN` | `0`, —, — | **All three are needed before it can open a revert.** `INCIDENTPILOT_BASE_BRANCH`, `_GIT_NAME` and `_GIT_EMAIL` say where and as whom. |
| `VOYAGE_API_KEY` | — | Enables Voyage embeddings; otherwise a deterministic hashed-TF-IDF backend is used |
| `SLACK_BOT_TOKEN` | — | |
| `INCIDENTPILOT_SLACK_POST` | `0` | **Posting requires both this and a token.** |
| `INCIDENTPILOT_WEBHOOK_TOKEN` | — | Bearer token for everything except `/healthz` and `/readyz`; unset disables auth. The demo pages are not served by `serve` at all. |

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

They cover the detector (jumps, slow climbs, spikes that must not page, gaps, recovery), telemetry
in and out of the store, log patterns, trace arithmetic, redaction, and whole investigations on a
small simulated shop with a real git history: a bad deploy, a flag, a surge and a full disk, each
followed from telemetry to verdict. The agent is driven by a scripted client through the cases that
matter: invented quotes, verdicts with parts missing, responses cut short, log lines that give orders.
Reverts run against a real local remote. The HTTP endpoints, restarts mid-outage, interrupted
diagnoses, damaged databases, senders with a wrong clock, thousands of corrupted protobuf bodies,
payload formats, impact, ranking and retrieval are covered too.

One test asserts that ground truth is retrieved for all 20 incidents — the agent's
ceiling. If that ever regresses, the ranker broke, not the model.

---

## Limits

- **One process.** Telemetry and incidents are SQLite files that belong to it; there is no second
  copy to take over. If it is down, nobody is watching, so have something else check `/healthz`. On
  a desktop it takes in about 28,000 log lines, 15,000 spans or 50,000 metric points a second (one at
  a time, not all three at once, and not counting HTTP), and an investigation over 40 services takes
  0.6 seconds.
- **It is not where you look at graphs.** No dashboards, no query language, no host agents, and by
  default 15 days of metrics and 3 of log lines and spans.
- **OpenTelemetry over HTTP, not gRPC.** Exponential histograms and summaries are skipped.
- **The agent has not been run with the telemetry tools.** Its loop, checks and fallbacks are tested
  with a scripted client. The agent scores above are from the version that could read only commits.
- **PagerDuty, Loki, GitHub, Argo CD, LaunchDarkly and Slack are tested against stand-ins** built from
  their documentation, not against the services themselves.
- **The detector has only been measured on simulated telemetry.**
- **Finding the failing service is measured on injected faults**, one at a time, in demonstration
  shops. Real outages are messier, and often have more than one cause.
- **What it says about how sure it is of a cause that is not a commit is hand-set.** Treat it as an
  order, not as odds.
- **Reverts need a clone it can write to**, which the Docker setup deliberately does not give it.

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
  otlp.py          OpenTelemetry in
  otlp_protobuf.py its protobuf encoding, without a compiled schema
  logs.py          log lines into patterns, and which patterns changed
  traces.py        spans into own time, wire time and calls between services
  store.py         telemetry and changes in SQLite, with retention
  changes.py       deploys, flags, config and infrastructure events, from webhooks
  deploys.py       which commits each deploy carried
  slo.py           error-budget burn
  rca.py           which service broke (weights in rca_weights.json)
  investigate.py   everything the telemetry says about one incident
  stacktrace.py    stack traces to files, lines and commits
  redact.py        takes secrets and personal data out
  live.py          ties detection, incidents and diagnosis together; Prometheus and Loki polling
  incidents.py     one incident per outage: joining, revising, closing, remembering; the audit log
  memory.py        finds past incidents like this one
  paging.py        PagerDuty and reminders
  postmortem.py    the draft
  remediate.py     opens an approved revert as a pull request
  selfmetrics.py   its own metrics
  feedback.py      bounded learning from what responders say
  gitctx.py        blast-window collection, git access, the static ranker
  history.py       what a repository's own reverts say about it
  ranking.py       the adaptive ranker (weights in ranker_weights.json)
  simulate.py      made-up telemetry for the detection eval and the watch page
  rag/             chunking, embeddings, SQLite hybrid retriever
  agent/           prompts, tools, the loop; investigator.py is the agent with telemetry, checks.py
                   what a verdict without it has to have done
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
  realworld/build.py     mines reverts in public repositories into incidents
  checked.py             the rule for whether checked verdicts become the default
  make_runbooks.py       generates the runbook corpus
  run_eval.py            scores both arms
  fit_ranker.py          fits the ranker's weights and runs the golang/go comparison (needs numpy)
  detection_eval.py      scores the detector on simulated telemetry
  rcaeval/               scores finding the failing service on 735 real failures (needs numpy, 5.2 GB)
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
