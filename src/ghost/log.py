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

# Token shapes worth masking even if we were never told the exact value.
_SECRET_PATTERNS = [
    re.compile(r"gsk_[A-Za-z0-9]{8,}"),  # Groq
    re.compile(r"tvly-[A-Za-z0-9_\-]{8,}"),  # Tavily
    re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),  # OpenAI-style
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{8,}"),
]


_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def scrub(text: str) -> str:
    """Replace lone UTF-16 surrogates with a visible `\\uXXXX`. NTFS file names and model output
    can hold them; they cannot be encoded as UTF-8 (a request body, an SQLite text value). The
    escape keeps two different names different, which `?` or dropping the character would not."""
    return _LONE_SURROGATE.sub(lambda m: f"\\u{ord(m.group()):04x}", text)


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    for value in secrets:
        if value:
            text = text.replace(value, "***")
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(lambda m: (m.group(1) if m.groups() else "") + "***", text)
    return text


class JsonFormatter(logging.Formatter):
    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets = [s for s in secrets if s]

    def add_secret(self, value: str) -> None:
        if value:
            self._secrets.append(value)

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
    """Redact one more value (the UI's launch token, made after logging was set up) from now on."""
    for handler in logging.getLogger().handlers:
        if isinstance(handler.formatter, JsonFormatter):
            handler.formatter.add_secret(value)
