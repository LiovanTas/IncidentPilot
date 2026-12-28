"""Read logs the way a person does: not line by line, but by what is new and what is surging.

Lines are grouped into patterns by masking what varies (ids, numbers, addresses) and merging what
still differs in a word or two. Each pattern is then compared with its own past: "connection
refused <*>" appearing 400 times in five minutes, having never been seen, is evidence; the same
warning that has been printed every minute for a week is not.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field

from .redact import redact

WILD = "<*>"
SIMILAR = 0.7               # share of words two lines must have in common to be one pattern
MAX_TOKENS = 60             # words of a line that take part in matching
MAX_PATTERNS = 5_000        # per miner; beyond it, new shapes are filed together

_VARIABLE = re.compile(r"""
    \b\d{4}[-/]\d\d[-/]\d\d(?:[T ]\d\d:\d\d(?::\d\d)?[\d.,]*(?:Z|[+-]\d\d:?\d\d)?)?
  | \b\d\d:\d\d:\d\d[\d.,]*
  | \b[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\b
  | \b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b
  | \b0x[0-9a-fA-F]+\b
  | \b(?=[0-9a-fA-F]*\d)(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{8,}\b
  | (?<![A-Za-z_])[-+]?\d[\d,.]*(?:[eE][-+]?\d+)?(?:ns|us|µs|ms|s|m|h|%|[KMG]i?B|B)?\b
""", re.X)
# These numbers are the message, not a detail of it.
_MEANINGFUL = re.compile(r"(?:status|code|errno|http/\d(?:\.\d)?\"?)\W{0,4}$", re.I)

_LEVEL = re.compile(r"\b(fatal|critical|crit|panic|emerg|error|err|severe|warning|warn|notice|info|debug|trace)\b", re.I)
_LEVELS = {"fatal": "error", "critical": "error", "crit": "error", "panic": "error", "emerg": "error",
           "error": "error", "err": "error", "severe": "error", "warning": "warn", "warn": "warn",
           "notice": "info", "info": "info", "debug": "debug", "trace": "debug"}
_BAD_WORDS = re.compile(r"\b\w*(?:Exception|Error)\b(?!\s*[:=]?\s*(?:0|null|none|false)\b)|Traceback \(most recent"
                        r"|\b(?:refused|timed out|timeout|unreachable|OOMKilled|out of memory|segfault|deadlock)\b")
LEVEL_WEIGHT = {"error": 1.0, "warn": 0.6, "info": 0.25, "debug": 0.15}


def mask(text: str) -> str:
    """The line with everything that varies from one occurrence to the next blanked out."""
    def blank(m: re.Match) -> str:
        if len(m[0]) <= 5 and _MEANINGFUL.search(m.string, max(0, m.start() - 14), m.start()):
            return m[0]
        return WILD
    return _VARIABLE.sub(blank, text)


def parse_line(raw: str, level: str | None = None) -> tuple[str, str]:
    """(level, message) from a raw line: plain text, or one JSON object per line."""
    text = raw.strip()
    if text.startswith("{") and text.endswith("}"):
        try:
            body = json.loads(text)
        except ValueError:
            body = None
        if isinstance(body, dict):
            said = next((body[k] for k in ("message", "msg", "log", "text", "event") if body.get(k)), None)
            detail = next((body[k] for k in ("error", "err", "exception", "stack_trace", "stack") if body.get(k)), None)
            level = level or next((str(body[k]) for k in ("severity", "level", "lvl", "loglevel") if body.get(k)), None)
            if said is not None:
                text = str(said) if not detail or str(detail) in str(said) else f"{said}: {detail}"
    if level:
        known = _LEVELS.get(level.strip().lower())
        if known:
            return known, text
    # A line that states its level means it: "INFO Mapped ... throws IOException" is a route being
    # registered. Only a line that states none is judged by its words.
    found = _LEVEL.search(text[:160])
    if found:
        return _LEVELS[found[1].lower()], text
    return "error" if _BAD_WORDS.search(text[:2000]) else "info", text


@dataclass
class Pattern:
    id: int
    tokens: list[str]
    level: str
    example: str                        # the first line seen, redacted

    @property
    def text(self) -> str:
        return " ".join(self.tokens)


class PatternMiner:
    """Assigns every line a pattern, learning them as it goes (after Drain, He et al. 2017)."""

    def __init__(self) -> None:
        self.patterns: dict[int, Pattern] = {}
        self._groups: dict[tuple[int, str], list[Pattern]] = {}
        self._exact: dict[tuple[str, str], int] = {}

    def add(self, message: str, level: str = "info") -> int:
        first_line = message.split("\n", 1)[0][:1000]
        masked = mask(first_line)
        key = (level, masked)
        known = self._exact.get(key)
        if known is not None:
            return known
        tokens = masked.split()[:MAX_TOKENS] or ["(empty)"]
        # A word with a digit left in it is an identifier of some kind; do not split on it.
        head = tokens[0] if not any(c.isdigit() or c == "*" for c in tokens[0]) else WILD
        group = self._groups.setdefault((len(tokens), f"{level} {head}"), [])
        best, score = None, 0.0
        for pattern in group:
            same = sum(a == b for a, b in zip(pattern.tokens, tokens)) / len(tokens)
            if same > score:
                best, score = pattern, same
        if best is not None and (score >= SIMILAR or len(self.patterns) >= MAX_PATTERNS):
            best.tokens = [a if a == b else WILD for a, b in zip(best.tokens, tokens)]
        else:
            best = Pattern(len(self.patterns) + 1, tokens, level, redact(message[:2000]))
            self.patterns[best.id] = best
            group.append(best)
        if len(self._exact) >= 200_000:
            self._exact.clear()
        self._exact[key] = best.id
        return best.id


# ------------------------------------------------------------------------- then and now


@dataclass
class LogChange:
    """One pattern whose rate changed when the trouble began."""

    service: str
    pattern: str
    level: str
    example: str
    before_per_min: float
    after_per_min: float
    count: int                          # since the start
    first_seen: float                   # epoch seconds, since the start
    score: float
    kind: str = field(init=False)       # new | surging | quiet

    def __post_init__(self) -> None:
        self.kind = ("quiet" if self.after_per_min < self.before_per_min
                     else "new" if self.before_per_min == 0 else "surging")


def surprise(before: float, minutes_before: float, after: float, minutes_after: float) -> float:
    """How unlike its own past a count is: twice the log-likelihood ratio of a changed rate,
    signed by direction. Around 4 is a coincidence, 20 is not."""
    expected = (before + 0.5) * minutes_after / max(minutes_before, 1e-9)
    if after <= 0:
        return -2.0 * expected if before else 0.0
    ratio = 2.0 * (after * math.log(after / expected) - (after - expected))
    return math.copysign(max(ratio, 0.0), after - expected)


def log_changes(counts: dict[tuple[str, int], tuple[float, float, float]], patterns: dict[int, Pattern],
                minutes_before: float, minutes_after: float, floor: float = 6.0) -> list[LogChange]:
    """What changed, most telling first. `counts` maps (service, pattern id) to how often it was
    seen before the start, since the start, and when it was first seen since."""
    out = []
    for (service, pid), (before, after, first) in counts.items():
        s = surprise(before, minutes_before, after, minutes_after)
        if abs(s) < floor:
            continue
        p = patterns[pid]
        # Falling silent is a symptom too, but a weaker one: less traffic does it as well.
        weight = LEVEL_WEIGHT.get(p.level, 0.25) * (1.0 if s > 0 else 0.3)
        out.append(LogChange(service, p.text, p.level, p.example, before / max(minutes_before, 1e-9),
                             after / max(minutes_after, 1e-9), int(after), first,
                             round(weight * math.log1p(abs(s)), 3)))
    out.sort(key=lambda c: -c.score)
    return out
