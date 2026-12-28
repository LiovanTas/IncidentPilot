# Roadmap 2: an investigator, not a commit ranker

Written 2026-12-27, before the work below was started or measured. As in `ROADMAP.md`, targets are
fixed first so a result can miss them, and outcomes are filled in afterwards.

## What "as good as Datadog" means here

Datadog is a data platform with hundreds of integrations and years of storage behind it. This does
not try to be that. It aims at the part that sits on top: noticing a problem, investigating it, and
handing a responder an answer they can check. That part can run on whatever telemetry a team has.

What Datadog's own documentation says its version does, against this project before this work:

| | Datadog (Bits, Watchdog) | IncidentPilot before |
| --- | --- | --- |
| Evidence it can read | Metrics, logs, traces, change events, source code | Commits and runbooks |
| How it reasons | Hypotheses, tested against telemetry, kept or dropped | Reads diffs of a ranked list |
| Causes it can name | Deploys, traffic, instance failure, full disk, code | One commit, or "none" |
| Bad deploys | Compares error types and rates between versions | Dates a commit by when it merged |
| Service map | Built from traces | Typed by hand |
| When unsure | "Inconclusive" | `needs_human` |
| Memory | Reuses past investigations and corrections | Moves ranking weights |
| Acting | Suggests a fix, notifies Slack and paging tools | Writes a brief |

## Phase 1: Real failures to measure against

- [x] RCAEval: 735 failures injected into three real, running systems, with metrics, logs and traces.
- [x] A harness that scores any method on it the way the paper does (AC@1, AC@3, Avg@5).

**Rules, fixed now.** Online Boutique and Sock Shop are for development. Train Ticket is the held-out
system: it is five times larger, it is where the published scores are, and it gets scored once.

**Outcome.** All 735 cases are read. BARO, reimplemented in the harness, gives the paper's RE2 Train
Ticket numbers exactly (0.67 / 0.82 / 0.80, and the same Avg@5 for each of the six faults), so the
harness scores the way the paper does. Train Ticket was scored once, on 2026-12-27.

## Phase 2: Find the service that broke

- [x] Score every service from its metrics, logs and traces together.
- [x] Build the service map from traces instead of requiring one.
- [x] Say what kind of failure it looks like (CPU, memory, disk, network, code), not only where.

**Target:** on held-out Train Ticket (RE2), beat the best published average I found, multi-source BARO:
AC@1 0.69, AC@3 0.82, Avg@5 0.81.

**Outcome: met.** 0.87 / 0.99 / 0.96 when told when the fault began, as the published methods are, and
0.83 / 0.96 / 0.93 when it had to work that out. Weakest on packet loss: named first in 6 of 15.

## Phase 3: Read logs like a person does

- [x] Group log lines into patterns; report what is new or surging since the start.
- [x] Read stack traces, and connect the file and line to the commits that touched them.
- [x] Remove secrets and personal data before anything reaches a model or a report.

**Target:** on the code-level faults (RE3), the failing service is in the top 3 at least 90% of the
time on the held-out system.

**Outcome: met only when told the start time.** Exactly 90% (27 of 30) with it, 70% without, and the
second is how it runs in production. It is also no better than BARO here (0.73 / 0.90 / 0.85 against
0.73 / 0.90 / 0.87).

On the development systems, wherever it was right with the true start and wrong with its own, its own
was off by nearly two minutes or more. Few metrics move when the fault is in the code, so a chance
cluster of unrelated ones outvoted the errors. Failures now count five times as much as other signals
when dating an outage. On Sock Shop's code faults, with the service left out of the fit, that takes the
estimated-start score from 0.63 / 0.83 / 0.79 to 0.80 / 0.87 / 0.86, still short of 90% in the top 3.
Train Ticket was not scored again.

## Phase 4: Every kind of change, dated by when it reached production

- [x] Deploys, feature flags, config, infrastructure and scaling events, from webhooks.
- [x] A commit counts from when it was deployed, not merged. The old roadmap calls this the largest
      gap between the benchmark and production.
- [x] Compare a new version's errors and latency with the one before it.

**Outcome.** Built and tested on simulated deploys with a real git history. No public benchmark has
telemetry, deploys and guilty commits together, so what it adds to accuracy is not measured, and how
much weight it carries is set by hand.

## Phase 5: An agent that investigates

- [x] Tools for metrics, logs, traces, changes and past incidents.
- [x] Explicit hypotheses, each ending supported, refuted or untested.
- [x] Verdicts that can name any cause, or be inconclusive.
- [x] Every claim cites a tool result, and citations that do not exist are caught.
- [x] Telemetry is untrusted: a log line must not be able to give the agent orders.

**Outcome.** Built, and tested with a scripted client: invented quotes, commits and services are caught
and handed back, and what cannot be verified is removed. **It has never been run with a model**, so
there is no accuracy number for it.

## Phase 6: Fit for running

- [x] A real database: telemetry with retention, incidents, and what was learned.
- [x] Standard inputs: OpenTelemetry, Prometheus, Loki, GitHub, Kubernetes, Alertmanager.
- [x] Error-budget burn alerts.
- [x] Acknowledge, assign, escalate; a postmortem draft; PagerDuty.
- [x] Remediation that a person approves before anything happens.
- [x] It reports on itself: its own metrics, and an audit log of everything it did.

**Outcome.** Built, and tested against stand-ins for each outside service rather than the services. Found
on the way and fixed: the server exposed the demo's paid agent runs without a token; an incident whose
first diagnosis was interrupted never got another; one sender with a fast clock could blind the
detector to a metric; a team without a hand-written service map got an incident per service.

Starting the real server and sending it an outage found two more that the tests had missed. A metric
whose first value was exactly zero, which is what a healthy error rate looks like, crashed the detector
and failed the request that carried it. And asking what changed at a given moment ignored any trace
that had come in during the last half minute or so. Both are fixed and have tests.

## What still separates it from Datadog

- **Scale.** One process and one SQLite file, against a distributed platform. About
  28,000 log lines, 15,000 spans or 50,000 metric points a second on a desktop, one kind at a time.
- **Reach.** A handful of standard inputs, against hundreds of integrations and their own agents.
- **Looking around.** No dashboards or query language: it answers "what broke", not "show me".
- **Proof in production.** Its numbers come from benchmarks and simulations. Nobody has been paged by it.
