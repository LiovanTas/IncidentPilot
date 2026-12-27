"""End-to-end incident response: alert in, diagnosis + Slack brief + report out."""

from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable

from . import report as report_mod
from . import slack as slack_mod
from .agent import AgentUnavailable, DiagnosisAgent, ToolContext, heuristic_diagnosis
from .config import Config, load_config
from .gitctx import LEAD_MINUTES, GitRepo
from .impact import dependents_of, estimate_impact, load_topology
from .ingest import alert_keywords
from .models import Alert, IncidentResult, make_incident_id, utcnow
from .rag import RunbookIndex
from .ranking import Ranking, RankerWeights, rank_static, rank_window

log = logging.getLogger("incidentpilot.pipeline")

# Errors that will recur identically on every incident: bad credentials, a model the
# account cannot reach, a malformed request. Retrying or degrading past these produces
# results that look real and are not.
_FATAL_STATUS = {401, 403, 404}
_FATAL_TYPES = {
    "AuthenticationError", "PermissionDeniedError", "NotFoundError", "APIConnectionError",
}


class AgentConfigError(RuntimeError):
    """The agent cannot run at all. Distinct from a single incident failing."""


def is_fatal_config_error(exc: BaseException) -> bool:
    if isinstance(exc, AgentConfigError):
        return True
    if getattr(exc, "status_code", None) in _FATAL_STATUS:
        return True
    return type(exc).__name__ in _FATAL_TYPES


class IncidentPilot:
    """Holds the expensive, reusable pieces (git handle, runbook index, topology)."""

    def __init__(self, config: Config | None = None, repo: GitRepo | None = None,
                 index: RunbookIndex | None = None):
        self.config = config or load_config()
        self.repo = repo or GitRepo(self.config.repo_path)
        self.topology = load_topology(str(self.config.topology_path))
        self.index = index or RunbookIndex(self.config.index_path)
        if self.index.size == 0:
            count = self.index.build(self.config.runbook_dir)
            log.info("indexed %d runbook chunks from %s", count, self.config.runbook_dir)
        self._agent: DiagnosisAgent | None = None
        # What responders have taught it (feedback.py). Unset, the shipped weights apply.
        self.weights: RankerWeights | None = None
        self.confirmed: frozenset[str] = frozenset()

    # ------------------------------------------------------------------ helpers

    def _get_agent(self) -> DiagnosisAgent | None:
        if self._agent is not None:
            return self._agent
        if not self.config.has_anthropic_key:
            return None
        try:
            self._agent = DiagnosisAgent(
                model=self.config.model, effort=self.config.effort,
                max_tokens=self.config.max_tokens, max_turns=self.config.max_agent_turns,
                prefetch_diffs=self.config.prefetch_diffs,
                enable_read_file=self.config.enable_read_file,
                escalate_below=self.config.escalate_below,
                show_reasoning=self.config.show_reasoning,
            )
        except AgentUnavailable as exc:
            log.warning("agent unavailable, falling back to heuristic: %s", exc)
            return None
        return self._agent

    def _topology_summary(self, service: str) -> dict[str, Any]:
        spec = self.topology.get("services", {}).get(service, {})
        return {
            "depends_on": spec.get("depends_on", []),
            "called_by": dependents_of(service, self.topology),
            "owner": spec.get("owner", "unknown"),
            "tier": spec.get("tier", "?"),
        }

    def _runbook_query(self, alert: Alert) -> str:
        parts = [alert.service, alert.title, alert.description]
        parts.extend(f"{k} {v}" for k, v in alert.labels.items() if k != "service")
        return " ".join(p for p in parts if p)[:600]

    def rank(self, repo: GitRepo, alert: Alert, lookback_hours: float, limit: int) -> Ranking:
        if self.config.ranker == "static":
            return rank_static(repo, alert, self.topology, lookback_hours, limit)
        return rank_window(repo, alert, self.topology, lookback_hours, limit,
                           weights=self.weights, confirmed=self.confirmed)

    # --------------------------------------------------------------------- main

    def handle(self, alert: Alert, use_agent: bool = True,
               on_event: Callable[[dict[str, Any]], None] | None = None,
               incident_id: str | None = None) -> IncidentResult:
        """Diagnose one alert. `on_event`, when given, receives every stage as it completes
        -- alert, shortlist, runbooks, impact, the agent's steps, the verdict -- for callers
        that show the investigation live. It changes nothing about the result."""
        emit = on_event or (lambda event: None)
        started = utcnow()
        incident_id = incident_id or make_incident_id(alert)
        log.info("%s: %s", incident_id, alert.summary_line)
        emit({"type": "alert", "incident_id": incident_id, "alert": alert.to_dict()})

        # Every git query for this incident sees the repository as it stood when the alert
        # fired. Live, that is HEAD. Replaying a past incident, anything later -- a revert,
        # a fix -- would hand the agent the answer.
        repo = self.repo.at(alert.started_at + timedelta(minutes=LEAD_MINUTES))

        ranking = self.rank(repo, alert, self.config.lookback_hours, self.config.max_candidates)
        candidates = ranking.candidates
        runbooks = self.index.search(self._runbook_query(alert), top_k=self.config.top_k)
        impact = estimate_impact(alert, self.topology)

        ranker = heuristic_diagnosis(alert, candidates, runbooks, ranking.none_probability)
        emit({"type": "candidates", "lookback_hours": ranking.lookback_hours,
              "candidates": [c.to_dict() for c in candidates],
              "considered": ranking.considered, "none_probability": ranking.none_probability,
              "basis": ranking.basis, "ranker_pick": ranker.offending_sha})
        emit({"type": "runbooks", "runbooks": [r.to_dict() for r in runbooks]})
        emit({"type": "impact", "impact": impact.to_dict()})

        tool_calls: list = []
        usage: dict[str, int] = {}
        agent = self._get_agent() if use_agent else None

        if agent is None:
            diagnosis = ranker
        else:
            ctx = ToolContext(
                alert=alert, repo=repo, index=self.index, topology=self.topology,
                candidates=candidates, lookback_hours=ranking.lookback_hours,
                keywords=alert_keywords(alert), none_probability=ranking.none_probability,
                rank=lambda probe, hours, limit: self.rank(repo, probe, hours, limit),
            )
            try:
                diagnosis, tool_calls, usage = agent.run(
                    ctx, runbooks, impact.to_dict(), self._topology_summary(alert.service),
                    on_event=on_event,
                )
            except Exception as exc:
                # A bad key or a revoked token will fail identically on every incident.
                # Falling back silently would hand back 20 heuristic verdicts wearing an
                # agent label, so configuration errors stop the run instead.
                if is_fatal_config_error(exc):
                    raise AgentConfigError(
                        f"{type(exc).__name__}: {exc}. The agent cannot run until this is fixed."
                    ) from exc
                log.warning("agent failed on %s (%s: %s); falling back to the heuristic ranker",
                            incident_id, type(exc).__name__, exc)
                diagnosis = heuristic_diagnosis(alert, candidates, runbooks, ranking.none_probability)
                diagnosis.needs_human = True
                diagnosis.reasoning = f"Agent error ({type(exc).__name__}: {exc}). " + diagnosis.reasoning

        emit({"type": "verdict", "diagnosis": diagnosis.to_dict()})
        return IncidentResult(
            incident_id=incident_id, alert=alert, candidates=candidates, runbooks=runbooks,
            diagnosis=diagnosis, impact=impact, tool_calls=tool_calls,
            started_at=started, finished_at=utcnow(), usage=usage,
        )

    def publish(self, result: IncidentResult, repo_url: str = "",
                announce: bool = True) -> dict[str, Any]:
        """Write the report + Slack payload, and post the brief when enabled. `announce=False`
        refreshes the files without posting again."""
        out_dir = Path(self.config.out_dir)
        report_path = report_mod.write_report(result, out_dir, repo_url)
        json_path = report_mod.write_json(result, out_dir)
        slack_outcome = slack_mod.deliver(
            result, out_dir, self.config.slack_channel, self.config.slack_post and announce, repo_url
        )
        return {
            "incident_id": result.incident_id,
            "report_path": str(report_path),
            "json_path": str(json_path),
            **slack_outcome,
        }

    def respond(self, alert: Alert, use_agent: bool = True, repo_url: str = "") -> dict[str, Any]:
        result = self.handle(alert, use_agent=use_agent)
        outcome = self.publish(result, repo_url)
        outcome["diagnosis"] = result.diagnosis.to_dict()
        outcome["impact"] = result.impact.to_dict()
        return outcome
