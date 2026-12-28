"""The agent loop.

A hand-written tool-use loop rather than the SDK's tool runner, for two reasons: the
resolution report needs the full tool transcript (what was inspected, in what order,
and how long each call took), and the eval needs a hard turn ceiling per incident so
one pathological run cannot spend the whole budget.

The model comes from config, with adaptive thinking, effort from config, streaming so
long investigations do not hit the HTTP timeout, and a prompt-cache breakpoint on the
static system prompt.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable

from ..models import Alert, CommitCandidate, Diagnosis, RunbookChunk, ToolCall
from . import checks, investigator
from .prompts import (CHECKED_PROMPT, READING_TOOL, SECOND_READER_PROMPT, SYSTEM_PROMPT, build_incident_prompt,
                      second_reader_prompt)
from .tools import TERMINAL_TOOL, ToolContext, dispatch, tools_for

log = logging.getLogger("incidentpilot.agent")

FALLBACK_BETA = "server-side-fallback-2026-07-01"

# Server-side refusal fallbacks are only requested on models they are documented for.
# Anything else gets a plain request rather than a parameter it may not accept.
FALLBACK_MODELS = frozenset({
    "claude-opus-5", "claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-5", "claude-sonnet-5-6",
    "claude-fable-5-1", "claude-fable-5-2"})

# A response cut off here can hold a tool call with half its arguments, which still parses.
_CUT_SHORT = frozenset({"max_tokens", "schema_enforcement_failed"})
MOST_TOKENS = 64_000


class AgentUnavailable(RuntimeError):
    """Raised when the Anthropic SDK or credentials are missing."""


def _accumulate(usage: dict[str, int], response: Any, follows: bool = True) -> None:
    """Add one response's tokens. `follows` is False for a request that starts a conversation."""
    src = getattr(response, "usage", None)
    if not src:
        return
    for field in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                  "cache_creation_input_tokens"):
        value = getattr(src, field, None)
        if isinstance(value, int):
            usage[field] = usage.get(field, 0) + value

    # Every request after the first in one conversation re-sends a prefix the previous
    # request just cached, so it must read something. One that reads nothing is a
    # partial miss that a whole-run total would hide: something in the prefix changed,
    # or the conversation outgrew the 20-block lookback window.
    usage["requests"] = usage.get("requests", 0) + 1
    if follows and usage["requests"] > 1 and not getattr(src, "cache_read_input_tokens", 0):
        usage["uncached_followups"] = usage.get("uncached_followups", 0) + 1


def _diagnosis_from_tool_input(payload: dict[str, Any]) -> Diagnosis:
    sha = str(payload.get("offending_sha") or "").strip()
    return Diagnosis(
        root_cause=str(payload.get("root_cause", "")).strip(),
        offending_sha=sha or None,
        confidence=float(payload.get("confidence", 0.0)),
        reasoning=str(payload.get("reasoning", "")).strip(),
        evidence=[str(x) for x in payload.get("evidence", [])],
        ruled_out=[str(x) for x in payload.get("ruled_out", [])],
        runbook_ids=[str(x) for x in payload.get("runbook_ids", [])],
        remediation=[str(x) for x in payload.get("remediation", [])],
        rollback_command=str(payload.get("rollback_command", "")).strip(),
        needs_human=bool(payload.get("needs_human", False)),
        source="agent",
    )


# The static ranker's measured top-1 precision on the replay corpus (eval/run_eval.py). It is
# a candidate generator, not a diagnostician: 100% top-3 recall, ~35% top-1. The adaptive
# ranker does not use this: it reports its own probability, under the same ceiling.
RANKER_BASE_PRECISION = 0.35

# It reads commit metadata and never a diff, so it is capped well below any threshold at
# which a verdict would be acted on unreviewed.
HEURISTIC_CONFIDENCE_CEILING = 0.45


def _ranker_confidence(top_score: float, margin: float, n_candidates: int) -> float:
    """Confidence for a metadata-only verdict, anchored to measured precision.

    Two earlier formulas keyed off the absolute score and off the margin. Both were
    uncalibrated, and the margin version was measurably worse. The reason is in the data:
    across the replay corpus the leader-to-runner-up margin is 0.061 when the ranker is
    right and 0.053 when it is wrong -- the distributions overlap almost entirely, so no
    monotone function of (score, margin) can separate the two.

    That is not a tuning failure, it is a statement about the inputs. Deciding between two
    plausible commits requires knowing what their diffs *do*, which is information the
    ranker never sees. So it reports a confidence anchored near its measured precision and
    defers; discriminating is the agent's job.
    """
    if n_candidates == 0:
        return 0.0
    nudge = min(margin, 0.15) if n_candidates > 1 else 0.0
    return round(min(HEURISTIC_CONFIDENCE_CEILING, RANKER_BASE_PRECISION + nudge), 2)


def heuristic_diagnosis(alert: Alert, candidates: list[CommitCandidate],
                        runbooks: list[RunbookChunk],
                        none_probability: float | None = None) -> Diagnosis:
    """Deterministic verdict from the ranker alone. `none_probability` is the adaptive ranker's
    estimate that no commit is to blame; past even odds, it blames nobody.

    Used when no Anthropic credentials are configured, when the agent exhausts its turn
    budget, and as the control arm in the eval so the LLM's contribution is measurable.
    """
    if not candidates:
        return Diagnosis(
            root_cause=f"No code change correlates with the {alert.service} alert in the blast window.",
            offending_sha=None, confidence=0.1,
            reasoning="No commit landed in the correlation window, so this is likely infrastructure, "
                      "traffic, or a dependency outside the repository.",
            evidence=[], ruled_out=[], runbook_ids=[rb.runbook_id for rb in runbooks[:2]],
            remediation=["Check infrastructure and third-party status dashboards.",
                         "Page the service owner if the error rate is still climbing."],
            needs_human=True, source="heuristic",
        )

    top = candidates[0]
    if none_probability is not None and none_probability >= 0.5:
        return Diagnosis(
            root_cause=f"No commit in the window stands out as the cause of the {alert.service} alert.",
            offending_sha=None, confidence=round(min(HEURISTIC_CONFIDENCE_CEILING, none_probability), 2),
            reasoning=f"The evidence puts {none_probability:.0%} on no commit being responsible. "
                      f"The best lead is {top.short_sha} ({top.subject[:80]}) at {top.score:.0%}.",
            ruled_out=[f"{c.short_sha} ({c.subject[:60]}) at {c.score:.0%}" for c in candidates[:3]],
            runbook_ids=[rb.runbook_id for rb in runbooks[:2]],
            remediation=["Check infrastructure, traffic and third-party status dashboards first.",
                         f"If those are clean, read the diff of {top.short_sha}."],
            needs_human=True, source="heuristic",
        )
    runner_up = candidates[1] if len(candidates) > 1 else None
    margin = top.score - runner_up.score if runner_up else top.score
    if none_probability is None:
        confidence = _ranker_confidence(top.score, margin, len(candidates))
    else:
        confidence = round(min(HEURISTIC_CONFIDENCE_CEILING, top.score), 2)

    return Diagnosis(
        root_cause=f"Likely caused by {top.short_sha}: {top.subject}",
        offending_sha=top.sha,
        confidence=confidence,
        reasoning="Ranked first by correlation heuristics: " + "; ".join(top.rationale),
        evidence=[f"{top.short_sha} touches {len(top.files)} files ({top.churn} lines) "
                  f"in {', '.join(top.services) or 'unmapped paths'}"],
        ruled_out=[f"{c.short_sha} ({c.subject[:60]}) scored {c.score}" for c in candidates[1:4]],
        runbook_ids=[rb.runbook_id for rb in runbooks[:2]],
        remediation=[f"Revert {top.short_sha} and redeploy {alert.service}.",
                     "Confirm the error rate returns to baseline within 10 minutes.",
                     "If it does not, widen the correlation window and re-run."],
        rollback_command=f"git revert --no-edit {top.short_sha}",
        # Always. A verdict from metadata alone is a lead to check, not a conclusion.
        needs_human=True,
        source="heuristic",
    )


class DiagnosisAgent:
    """Runs one incident to a verdict."""

    def __init__(self, model: str, effort: str = "high", max_tokens: int = 16000,
                 max_turns: int = 14, client: Any = None, prefetch_diffs: int = 0,
                 enable_read_file: bool = False, escalate_below: float = 0.0,
                 show_reasoning: bool = False, check_verdicts: bool = False):
        self.model = model
        self.effort = effort
        self.show_reasoning = show_reasoning
        self.max_tokens = max_tokens
        self.max_turns = max_turns
        self.prefetch_diffs = max(0, prefetch_diffs)
        self.escalate_below = escalate_below
        # Fixed for the agent's lifetime, so every request it sends shares one cache prefix.
        self.check_verdicts = check_verdicts
        self.tools = tools_for(enable_read_file, check_verdicts)
        self._use_fallbacks = model in FALLBACK_MODELS
        if client is not None:
            self.client = client
        else:
            try:
                import anthropic
            except ImportError as exc:  # pragma: no cover - depends on install
                raise AgentUnavailable("the `anthropic` package is not installed") from exc
            # Waiting out a rate limit beats answering an incident without the model.
            self.client = anthropic.Anthropic(max_retries=5)

    # ------------------------------------------------------------------ requests

    def _request_kwargs(self, messages: list[dict[str, Any]], system: str = SYSTEM_PROMPT,
                        tools: list[dict[str, Any]] | None = None,
                        max_tokens: int | None = None, cached: bool = True) -> dict[str, Any]:
        # Two cache breakpoints, each doing a different job:
        #
        # * On the system prompt: covers tools + system, which are identical for every
        #   incident, so the second alert in a burst reads them from cache.
        # * Top-level (automatic): placed on the last block of the conversation. Every
        #   turn of the loop resends the whole history -- alert, candidates, every diff
        #   read so far -- so turn N+1 reads everything up to turn N from cache and pays
        #   full price only for what is new. Without it, that history was re-billed at the
        #   full input rate on every turn, 44% of the cost of the last full run.
        thinking: dict[str, Any] = {"type": "adaptive"}
        if self.show_reasoning:
            thinking["display"] = "summarized"
        # A request that nothing will follow is not worth writing to the cache.
        cache: dict[str, Any] = {"cache_control": {"type": "ephemeral"}} if cached else {}
        return {
            "model": self.model,
            "max_tokens": max_tokens or self.max_tokens,
            "thinking": thinking,
            "output_config": {"effort": self.effort},
            **cache,
            "system": [{"type": "text", "text": system, **cache}],
            "tools": self.tools if tools is None else tools,
            "messages": messages,
        }

    def _create(self, messages: list[dict[str, Any]], **setup: Any) -> Any:
        """One streamed turn. Server-side refusal fallbacks are on by default; if the
        installed SDK or account does not know that beta, drop it and carry on."""
        kwargs = self._request_kwargs(messages, **setup)
        if self._use_fallbacks:
            try:
                with self.client.beta.messages.stream(
                    **kwargs, betas=[FALLBACK_BETA], fallbacks="default",
                ) as stream:
                    return stream.get_final_message()
            except Exception as exc:
                if not _is_unsupported_feature(exc):
                    raise
                log.warning("server-side fallbacks unavailable (%s); continuing without", exc)
                self._use_fallbacks = False
        with self.client.messages.stream(**kwargs) as stream:
            return stream.get_final_message()

    def _apply_escalation_policy(self, verdict: Diagnosis) -> Diagnosis:
        """Operator policy layered on the model's own judgement: below the threshold, a
        human reviews regardless of what the agent decided. Never lowers a flag."""
        if self.escalate_below and verdict.confidence < self.escalate_below and not verdict.needs_human:
            verdict.needs_human = True
            verdict.reasoning += (
                f" (Escalated by policy: confidence {verdict.confidence:.0%} is below the "
                f"{self.escalate_below:.0%} review threshold.)"
            )
        return verdict

    def _read_again(self, ctx: ToolContext, diffs: dict[str, str],
                    usage: dict[str, int]) -> dict[str, Any] | None:
        """What a reader who has seen none of the investigation makes of the same diffs. None when
        there is no usable answer, which must not cost the verdict it was meant to check."""
        messages = [{"role": "user", "content": second_reader_prompt(ctx.alert, diffs)}]
        try:
            response = self._create(messages, system=SECOND_READER_PROMPT, tools=[READING_TOOL],
                                    max_tokens=2 * self.max_tokens, cached=False)
        except Exception as exc:
            log.warning("the second reading failed (%s: %s)", type(exc).__name__, exc)
            return None
        _accumulate(usage, response, follows=False)
        if getattr(response, "stop_reason", None) != "tool_use":
            return None
        return next((dict(b.input) for b in response.content
                     if getattr(b, "type", None) == "tool_use" and isinstance(b.input, dict)), None)

    # ---------------------------------------------------------------------- loop

    def run(self, ctx: ToolContext, runbooks: list[RunbookChunk], impact: dict,
            topology_summary: dict, on_event: Callable[[dict[str, Any]], None] | None = None,
            ) -> tuple[Diagnosis, list[ToolCall], dict[str, int]]:
        """Investigate to a verdict. `on_event`, when given, receives each step as it
        happens -- reasoning summaries, notes, tool calls and their results -- so a caller
        can show the investigation live. It never changes what the agent does."""
        emit = on_event or (lambda event: None)
        # With telemetry it is a different investigation: other tools, another prompt, and a
        # verdict whose evidence is checked. Without, everything is as it was measured.
        full = ctx.telemetry is not None
        checked = self.check_verdicts and not full
        setup: dict[str, Any] = {"system": investigator.INVESTIGATOR_PROMPT,
                                 "tools": investigator.INVESTIGATOR_TOOLS} if full else {}
        if checked:
            setup["system"] = CHECKED_PROMPT
        trail = checks.Trail()
        shown: dict[str, str] = {"E0": investigator.in_words(ctx.findings)} if full and ctx.findings else {}
        handed_back = 0

        def without_agent(why: str) -> Diagnosis:
            """What the statistics say, when the model did not get to an answer."""
            verdict = heuristic_diagnosis(ctx.alert, ctx.candidates, runbooks, ctx.none_probability)
            if full and ctx.findings:
                verdict = investigator.without_model(ctx.alert, ctx.findings, verdict, ctx.candidates,
                                                     HEURISTIC_CONFIDENCE_CEILING)
            verdict.needs_human = True
            verdict.reasoning = f"{why} Heuristic verdict: {verdict.reasoning}"
            return verdict

        if full:
            prompt = investigator.first_message(ctx, runbooks, impact, topology_summary)
        else:
            prefetched = {c.sha: dispatch("get_commit_diff", {"sha": c.sha}, ctx)
                          for c in ctx.candidates[: self.prefetch_diffs]}
            for sha, diff in prefetched.items():
                trail.saw("get_commit_diff", {"sha": sha}, diff, len(ctx.candidates))
            prompt = build_incident_prompt(ctx.alert, ctx.candidates, runbooks, impact,
                                           topology_summary, prefetched=prefetched or None,
                                           considered=ctx.considered if checked else None)
        messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
        transcript: list[ToolCall] = []
        usage: dict[str, int] = {}

        for turn in range(self.max_turns):
            emit({"type": "thinking_started", "turn": turn + 1})
            response = self._create(messages, **setup)
            _accumulate(usage, response)
            if getattr(response, "stop_reason", None) == "model_context_window_exceeded":
                log.warning("the investigation outgrew the model's context on turn %d", turn)
                return without_agent("The investigation outgrew what the model can hold."), transcript, usage
            if getattr(response, "stop_reason", None) in _CUT_SHORT:
                # Nothing in it can be trusted to be whole, so it is dropped and asked for again.
                log.warning("response %d stopped early (%s); asking again", turn, response.stop_reason)
                setup["max_tokens"] = min(2 * (setup.get("max_tokens") or self.max_tokens), MOST_TOKENS)
                continue
            for block in response.content:
                kind = getattr(block, "type", None)
                if kind == "thinking" and getattr(block, "thinking", ""):
                    emit({"type": "reasoning", "turn": turn + 1, "text": block.thinking})
                elif kind == "text" and getattr(block, "text", "").strip():
                    emit({"type": "note", "turn": turn + 1, "text": block.text.strip()})

            if getattr(response, "stop_reason", None) == "refusal":
                details = getattr(response, "stop_details", None)
                reason = getattr(details, "explanation", None) or "request declined by safety classifier"
                log.warning("model refused on turn %d: %s", turn, reason)
                if full and ctx.findings:
                    return without_agent(f"The model declined the request ({reason})."), transcript, usage
                return _refusal_diagnosis(reason), transcript, usage

            tool_uses = [b for b in response.content if getattr(b, "type", None) == "tool_use"]
            messages.append({"role": "assistant", "content": response.content})

            if not tool_uses:
                # No tool call and no verdict: nudge once, then give up to the heuristic.
                if turn < self.max_turns - 1:
                    messages.append({
                        "role": "user",
                        "content": "You have not called submit_diagnosis yet. Call it now with your "
                                   "best verdict, using needs_human if the evidence is inconclusive.",
                    })
                    continue
                break

            results: list[dict[str, Any]] = []
            verdict: Diagnosis | None = None
            for block in tool_uses:
                args = dict(block.input) if isinstance(block.input, dict) else json.loads(block.input)
                if block.name == TERMINAL_TOOL:
                    answer = None if full else _diagnosis_from_tool_input(args)
                    wrong = investigator.problems(args, shown, ctx) if full else \
                        checks.problems(answer, trail, ctx) if checked else []
                    if wrong and handed_back < checks.RESUBMITS and turn < self.max_turns - 1:
                        handed_back += 1
                        emit({"type": "note", "turn": turn + 1, "text": "Verdict handed back: " + "; ".join(wrong)})
                        results.append({"type": "tool_result", "tool_use_id": block.id, "is_error": True,
                                        "content": "Not recorded. Fix these and submit again:\n- "
                                                   + "\n- ".join(wrong)})
                        continue
                    if full:
                        verdict = investigator.to_diagnosis(args, shown, ctx, wrong)
                    else:
                        verdict = checks.unsettled(answer, "Not checked as it should be: " + "; ".join(wrong)) \
                            if wrong else answer
                    transcript.append(ToolCall(
                        name=block.name, arguments=args,
                        result_preview="verdict recorded", duration_ms=0,
                    ))
                    results.append({"type": "tool_result", "tool_use_id": block.id,
                                    "content": "Diagnosis recorded. Investigation closed."})
                    continue

                step = len(transcript) + 1
                emit({"type": "tool_start", "step": step, "name": block.name, "args": args})
                started = time.perf_counter()
                if full:
                    output, failed = investigator.run_tool(block.name, args, ctx)
                    if not failed:
                        shown[f"E{step}"] = output
                    output = output if failed else f"[E{step}]\n{output}"
                else:
                    output = dispatch(block.name, args, ctx)
                    failed = output.startswith(("tool error", "git error"))
                    if not failed:
                        trail.saw(block.name, args, output, len(ctx.candidates))
                elapsed = int((time.perf_counter() - started) * 1000)
                emit({"type": "tool_result", "step": step, "name": block.name, "args": args,
                      "output": output[:6000], "ms": elapsed})
                transcript.append(ToolCall(
                    name=block.name, arguments=args,
                    result_preview=output[:280].replace("\n", " "), duration_ms=elapsed,
                ))
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": output,
                                **({"is_error": True} if failed else {})})

            if verdict is not None:
                if checked and not verdict.needs_human and trail.diffs:
                    emit({"type": "note", "turn": turn + 1, "text": "Reading the same diffs again, without the answer."})
                    diffs, started = checks.to_read_again(verdict, trail), time.perf_counter()
                    reading = self._read_again(ctx, diffs, usage)
                    verdict = checks.compare(verdict, reading, trail)
                    transcript.append(ToolCall(
                        name="second_reading", arguments={"commits": [sha[:10] for sha in diffs]},
                        result_preview=json.dumps(reading)[:280],
                        duration_ms=int((time.perf_counter() - started) * 1000)))
                return self._apply_escalation_policy(verdict), transcript, usage

            messages.append({"role": "user", "content": results})

        log.warning("agent exhausted %d turns without a verdict; using heuristic", self.max_turns)
        return without_agent("Agent did not converge within its turn budget."), transcript, usage


def _refusal_diagnosis(reason: str) -> Diagnosis:
    return Diagnosis(
        root_cause="Diagnosis not produced: the model declined the request.",
        offending_sha=None, confidence=0.0, reasoning=reason,
        evidence=[], ruled_out=[], runbook_ids=[],
        remediation=["Escalate to the on-call engineer; automated diagnosis is unavailable for this alert."],
        needs_human=True, source="agent",
    )


def _is_unsupported_feature(exc: Exception) -> bool:
    """True when the SDK/account does not support the fallbacks beta, as opposed to a
    real API failure we should surface."""
    if isinstance(exc, TypeError):
        return True
    text = str(exc).lower()
    markers = ("fallbacks", "unsupported beta", "unknown beta", "server-side-fallback",
               "unexpected keyword")
    return any(m in text for m in markers) and "rate" not in text
