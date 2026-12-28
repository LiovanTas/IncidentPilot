"""Runtime configuration, resolved from the environment with sane defaults.

Every field reads the environment when a Config is *constructed*, not when this module
is imported. The earlier version used plain `os.environ.get(...)` defaults, which Python
evaluates once at class definition -- so changing the environment after import had no
effect, and anything comparing configurations in one process (the hill-climb harness)
would have silently run every variant with the first one's settings.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]


def _env(name: str, default: str) -> Any:
    return field(default_factory=lambda: os.environ.get(name, default))


def _env_int(name: str, default: int) -> Any:
    return field(default_factory=lambda: int(os.environ.get(name, str(default))))


def _env_float(name: str, default: float) -> Any:
    return field(default_factory=lambda: float(os.environ.get(name, str(default))))


def _env_bool(name: str, default: bool = False) -> Any:
    def read() -> bool:
        raw = os.environ.get(name)
        if raw is None:
            return default
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    return field(default_factory=read)


def _env_path(name: str, default: Path) -> Any:
    return field(default_factory=lambda: Path(os.environ.get(name, str(default))))


@dataclass(frozen=True)
class Config:
    # --- Claude ---
    # Sonnet 5 by default: 40% of Opus 5's per-token price. The 18/20 benchmark result was
    # measured on claude-opus-5; set INCIDENTPILOT_MODEL=claude-opus-5 to reproduce it.
    model: str = _env("INCIDENTPILOT_MODEL", "claude-sonnet-5")
    effort: str = _env("INCIDENTPILOT_EFFORT", "high")
    max_tokens: int = _env_int("INCIDENTPILOT_MAX_TOKENS", 16000)
    max_agent_turns: int = _env_int("INCIDENTPILOT_MAX_TURNS", 14)

    # --- Agent behaviour (the knobs the hill-climb harness varies) ---
    # Inline the diffs of the top N candidates in the first prompt, saving the tool
    # round-trips the agent would otherwise spend fetching them one by one.
    prefetch_diffs: int = _env_int("INCIDENTPILOT_PREFETCH_DIFFS", 0)
    # Offer a tool that reads a whole file as it stood at a given commit, so the agent can
    # see what a changed constant actually controls rather than inferring it from a hunk.
    enable_read_file: bool = _env_bool("INCIDENTPILOT_ENABLE_READ_FILE", False)
    # Force human review whenever the agent's own confidence is below this. 0 disables.
    escalate_below: float = _env_float("INCIDENTPILOT_ESCALATE_BELOW", 0.0)
    # Without telemetry: hand back a verdict that rests on too few diffs or never looked past the
    # shortlist, and have a second reader confirm one that is sure of itself. See agent/checks.py.
    # Off until measured, because the published agent scores are without it.
    check_verdicts: bool = _env_bool("INCIDENTPILOT_CHECK_VERDICTS", False)
    # Ask the API for readable summaries of the model's reasoning. Visibility only: the
    # model thinks, and is billed, the same either way. The demo turns it on.
    show_reasoning: bool = _env_bool("INCIDENTPILOT_SHOW_REASONING", False)

    # --- Repo under investigation ---
    repo_path: Path = _env_path("INCIDENTPILOT_REPO", ROOT / "eval/fixtures/repo")

    # --- Correlation window ---
    lookback_hours: float = _env_float("INCIDENTPILOT_LOOKBACK_HOURS", 72.0)
    max_candidates: int = _env_int("INCIDENTPILOT_MAX_CANDIDATES", 12)
    # adaptive (ranking.py, fitted on past reverts) or static (the original fixed weights, kept
    # as the control arm; every agent result published so far was measured on top of it).
    ranker: str = _env("INCIDENTPILOT_RANKER", "adaptive")

    # --- RAG ---
    runbook_dir: Path = _env_path("INCIDENTPILOT_RUNBOOKS", ROOT / "runbooks")
    index_path: Path = _env_path("INCIDENTPILOT_INDEX", ROOT / "data/runbooks.db")
    embedding_backend: str = _env("INCIDENTPILOT_EMBEDDINGS", "auto")  # auto|voyage|hashed
    top_k: int = _env_int("INCIDENTPILOT_TOP_K", 5)

    # --- Topology / impact ---
    topology_path: Path = _env_path("INCIDENTPILOT_TOPOLOGY", ROOT / "data/topology.json")

    # --- Slack ---
    slack_channel: str = _env("SLACK_CHANNEL", "#incidents")
    slack_post: bool = _env_bool("INCIDENTPILOT_SLACK_POST", False)

    # --- Output ---
    out_dir: Path = _env_path("INCIDENTPILOT_OUT", ROOT / "out")

    # --- Watching ---
    # Incidents and everything learned from feedback live here between restarts.
    state_path: Path = _env_path("INCIDENTPILOT_STATE", ROOT / "data/incidents.json")
    # Set both to have `serve` pull metrics and notice incidents itself.
    prometheus_url: str = _env("INCIDENTPILOT_PROMETHEUS", "")
    queries_path: Path = _env_path("INCIDENTPILOT_QUERIES", ROOT / "data/queries.json")
    # The detector opens incidents unprompted; this caps what that can spend.
    agent_runs_per_hour: int = _env_int("INCIDENTPILOT_AGENT_RUNS_PER_HOUR", 20)

    # Metrics, logs, traces and changes sent to `serve`. Empty turns storing them off, and with it
    # everything that investigates them.
    telemetry_path: str = _env("INCIDENTPILOT_TELEMETRY", str(ROOT / "data/telemetry.db"))
    retention_days: float = _env_float("INCIDENTPILOT_RETENTION_DAYS", 15.0)
    raw_days: float = _env_float("INCIDENTPILOT_RAW_RETENTION_DAYS", 3.0)      # log lines and spans
    # Pull logs from Loki. The stream label names the service.
    loki_url: str = _env("INCIDENTPILOT_LOKI", "")
    loki_query: str = _env("INCIDENTPILOT_LOKI_QUERY", '{service=~".+"}')
    loki_label: str = _env("INCIDENTPILOT_LOKI_LABEL", "service")

    # --- Paging ---
    pagerduty_key: str = _env("PAGERDUTY_ROUTING_KEY", "")
    # Minutes until a reminder about an unacknowledged incident, e.g. "sev1=10,sev2=30". Empty: never.
    escalate_after: str = _env("INCIDENTPILOT_ESCALATE_AFTER", "")

    # --- Undoing a change (remediate.py). Off unless both are set. ---
    open_prs: bool = _env_bool("INCIDENTPILOT_OPEN_PRS", False)
    # Not the webhook token: whatever may send an alert should not be able to push a branch.
    approver_token: str = _env("INCIDENTPILOT_APPROVER_TOKEN", "")
    base_branch: str = _env("INCIDENTPILOT_BASE_BRANCH", "main")
    git_name: str = _env("INCIDENTPILOT_GIT_NAME", "IncidentPilot")
    git_email: str = _env("INCIDENTPILOT_GIT_EMAIL", "incidentpilot@localhost")

    # The demo pages, which anybody who can reach them may use, live agent runs included. On when
    # started with `incidentpilot demo`, off in the running service.
    demo: bool = _env_bool("INCIDENTPILOT_DEMO", False)

    # --- Webhook ---
    webhook_token: str = _env("INCIDENTPILOT_WEBHOOK_TOKEN", "")
    github_secret: str = _env("INCIDENTPILOT_GITHUB_SECRET", "")        # signs GitHub's webhooks

    @property
    def escalation_minutes(self) -> dict[str, float]:
        """{"sev1": 10.0, ...}. Raises on a typo: a reminder that silently never comes is worse."""
        out = {}
        for part in filter(None, (p.strip() for p in self.escalate_after.split(","))):
            severity, _, minutes = part.partition("=")
            if severity.strip() not in ("sev1", "sev2", "sev3") or not float(minutes or 0) > 0:
                raise ValueError(f"INCIDENTPILOT_ESCALATE_AFTER: cannot read {part!r}; use e.g. sev1=10,sev2=30")
            out[severity.strip()] = float(minutes)
        return out

    @property
    def has_anthropic_key(self) -> bool:
        return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


def load_env_file(path: Path = ROOT / ".env") -> None:
    """Settings from `.env`. Anything already set in the environment wins. The commands people type
    call this; importing does not, so a test can never pick up somebody's real key."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        name, is_setting, value = line.strip().removeprefix("export ").partition("=")
        if is_setting and name.strip() and not name.startswith("#"):
            os.environ.setdefault(name.strip(), value.strip().strip("\"'"))


def load_config(**overrides: Any) -> Config:
    """Resolve config from the environment now, then apply explicit overrides."""
    config = Config()
    return replace(config, **overrides) if overrides else config
