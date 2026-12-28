"""Take secrets and personal data out of telemetry.

Logs carry whatever a developer once printed. Everything that leaves this process -- to the
model, a report, Slack or a ticket -- goes through `redact` first, and so does everything that is
stored, so a leaked database does not leak a customer. What is removed is named in its place:
"password=[secret]" still tells a responder that a password was there.
"""

from __future__ import annotations

import ipaddress
import re

_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)
_URL_LOGIN = re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)")
_JWT = re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*")
_AUTH = re.compile(r"\b(bearer|basic)\s+[\w.~+/=-]{8,}", re.I)
_KNOWN_KEY = re.compile(
    r"\b(?:(?:AKIA|ASIA)[A-Z0-9]{16}|gh[pousr]_\w{20,}|github_pat_\w{20,}|glpat-[\w-]{16,}"
    r"|xox[abprs]-[\w-]{10,}|sk-[\w-]{16,}|[rs]k_(?:live|test)_\w{10,}|AIza[\w-]{30,}|npm_\w{30,})")
# The name has to end with the secret word, so token_count=5 and "tokens: 900" are left alone.
_NAMED = re.compile(
    r"(?P<name>\b[\w.-]*?(?P<kind>password|passwd|pwd|secret|credential|token|api[_-]?key|access[_-]?key"
    r"|authorization|cookie|session[_-]?id))(?P<eq>[\"']?\s*[:=]\s*[\"']?)(?P<value>[^\s\"',;&}\]]{3,})", re.I)
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
_CARD = re.compile(r"(?<![\d.-])(?:\d[ -]?){12,18}\d(?![\d.-])")
_SSN = re.compile(r"(?<![\d-])\d{3}-\d{2}-\d{4}(?![\d-])")
_IP = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])")
_ALWAYS_SECRET = {"password", "passwd", "pwd", "secret", "credential", "authorization", "cookie"}


def _named(m: re.Match) -> str:
    value, kind = m["value"], m["kind"].lower()
    if value.startswith("["):
        return m[0]                                 # already redacted
    # "unexpected token: foo" is a parser complaint, not a credential.
    if kind not in _ALWAYS_SECRET and not (len(value) >= 8 and any(c.isdigit() for c in value)):
        return m[0]
    return f"{m['name']}{m['eq']}[secret]"


def _card(m: re.Match) -> str:
    digits = [int(c) for c in m[0] if c.isdigit()]
    doubled = [d if i % 2 == 0 else (2 * d - 9 if d > 4 else 2 * d)
               for i, d in enumerate(reversed(digits))]
    return "[card]" if sum(doubled) % 10 == 0 and len(set(digits)) > 1 else m[0]


def _ip(m: re.Match) -> str:
    # Internal addresses say which machine; public ones say which person.
    try:
        return "[ip]" if ipaddress.ip_address(m[0]).is_global else m[0]
    except ValueError:
        return m[0]                                 # a version number, say


def redact(text: str) -> str:
    """The same text with secrets and personal data replaced. Redacting twice changes nothing."""
    if not text:
        return text
    if "-----BEGIN" in text:
        text = _PRIVATE_KEY.sub("[private key]", text)
    if "://" in text:
        text = _URL_LOGIN.sub("[login]", text)
    text = _JWT.sub("[token]", text)
    text = _AUTH.sub(lambda m: f"{m[1]} [token]", text)
    text = _KNOWN_KEY.sub("[key]", text)
    text = _NAMED.sub(_named, text)
    if "@" in text:
        text = _EMAIL.sub("[email]", text)
    text = _SSN.sub("[ssn]", text)
    text = _CARD.sub(_card, text)
    return _IP.sub(_ip, text)
