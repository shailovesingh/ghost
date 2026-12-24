"""Structured (JSON-lines) logging with secret redaction, using only the stdlib.

Every log line is one JSON object on stderr, so it is machine-parseable and
stdout stays free for command output. Redaction runs on the final serialized
line, so secrets are masked whether they appear in the message, in `extra=`
fields or in a traceback.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable
from datetime import UTC, datetime

# Attributes every LogRecord has; anything else came from `extra=`.
_STANDARD_ATTRS = set(vars(logging.makeLogRecord({}))) | {"message", "asctime"}

# A key starts where a word does, so that "disk-encryption-overview" is no key (A209). What is
# written just before it may be an escape: the log line is JSON, and addresses are percent-coded.
_START = (
    r"(?:(?<![A-Za-z0-9])|(?<=\\[nrtbf])|(?<=\\x[0-9a-fA-F]{2})|(?<=\\u[0-9a-fA-F]{4})"
    r"|(?<=[%=][0-9a-fA-F]{2}))"  # percent-coded in an address, "=3D" in mail text
)

# Token shapes worth masking even if we were never told the exact value.
_SECRET_PATTERNS = [
    re.compile(r"gsk_[A-Za-z0-9]{8,}"),  # Groq
    re.compile(r"tvly-[A-Za-z0-9_\-]{8,}"),  # Tavily
    re.compile(_START + r"sk-[A-Za-z0-9_\-]{16,}"),  # OpenAI-style
    re.compile(_START + r"(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})"),
    # a token holds a digit, or a capital after its first character; "bearer authentication" and
    # "Bearer Authentication" do not
    re.compile(r"((?i:bearer)\s+)(?=[0-9]|[A-Za-z._~+/=\-]+[0-9A-Z])[A-Za-z0-9._~+/=\-]{8,}"),
]


# Secrets that became known while running (the UI's launch token, the tokens of connected
# services): masked by every `redact`, so in the log, the audit log, memory, what is sent to the
# model and what a service sends back. Replaced, never changed in place (threads read it).
_added: frozenset[str] = frozenset()


_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def scrub(text: str) -> str:
    """Replace lone UTF-16 surrogates with a visible `\\uXXXX`. NTFS file names and model output
    can hold them; they cannot be encoded as UTF-8 (a request body, an SQLite text value). The
    escape keeps two different names different, which `?` or dropping the character would not."""
    return _LONE_SURROGATE.sub(lambda m: f"\\u{ord(m.group()):04x}", text)


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    for value in (*secrets, *_added):
        if value:
            text = text.replace(value, "***")
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(lambda m: (m.group(1) if m.groups() else "") + "***", text)
    return text


class JsonFormatter(logging.Formatter):
    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets = [s for s in secrets if s]

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        entry.update({k: v for k, v in vars(record).items() if k not in _STANDARD_ATTRS})
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return redact(json.dumps(entry, default=str), self._secrets)


def setup_logging(level: str = "INFO", secrets: Iterable[str] = ()) -> None:
    """Configure the root logger. Safe to call more than once."""
    handler = logging.StreamHandler()  # stderr
    handler.setFormatter(JsonFormatter(secrets))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)


def add_secret(value: str) -> None:
    """Redact one more value from now on, everywhere `redact` is used."""
    global _added
    if value:
        _added = _added | {value}
