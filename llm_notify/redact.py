"""Last-line filter for text leaving the machine: strip things that look like secrets, cap length.

This is a safety net, not a guarantee. The real rule (in the tool descriptions and
CLAUDE.md) is that agents send short status lines, never code, data or credentials.
"""
import re

MAX_LEN = 1500

_PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S),
     "[REDACTED PRIVATE KEY]"),
    (re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}"), "[REDACTED]"),               # Telegram bot token
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED]"),                # AWS access key id
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"), "[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), "[REDACTED]"),                       # OpenAI / Anthropic style
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"), "[REDACTED]"),               # Slack
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), "[REDACTED JWT]"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{12,}"), r"\1 [REDACTED]"),
    (re.compile(r"(\b[a-zA-Z][a-zA-Z0-9+.-]*://)[^\s/:@]+:[^\s/@]+@"), r"\1[REDACTED]@"),  # user:pass@ in URLs
    (re.compile(
        r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|client[_-]?secret"
        r"|connection[_-]?string|account[_-]?key)(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|\S+)"),
     r"\1\2[REDACTED]"),
]
_LONG_TOKEN = re.compile(r"[A-Za-z0-9+/=_-]{40,}")


def _long_token(m: re.Match) -> str:
    s = m.group(0)
    # Mixed-case + digits looks like a key; plain hex (git SHAs) and words pass through.
    if re.search(r"[a-z]", s) and re.search(r"[A-Z]", s) and re.search(r"\d", s):
        return "[REDACTED]"
    return s


def redact(text: str, max_len: int = MAX_LEN) -> str:
    text = str(text)
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    text = _LONG_TOKEN.sub(_long_token, text)
    if len(text) > max_len:
        text = text[: max_len - 14] + "… [truncated]"
    return text
