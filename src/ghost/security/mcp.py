"""The deterministic rules of a call to a connected service (9c).

The arguments are parsed strictly and once: what the owner is shown is made from the same object
that is sent. Everything that comes from the service (names, schemas, claims) is untrusted.
"""

from __future__ import annotations

import json
import math
import re
from typing import TYPE_CHECKING, Any

from ghost.log import redact
from ghost.security.approval import visible

if TYPE_CHECKING:
    from ghost.services.store import Services

MAX_ARGUMENT_BYTES = 32 * 1024
MAX_DEPTH = 12
_SIMPLE_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}")

WARNING = (
    "WARNING: This task has read private data. Check that none of it is below unless you want "
    "to send it."
)


class McpDenied(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def strict_json(text: str | bytes) -> Any:
    """JSON with no key twice, no NaN or Infinity and no lone surrogate. `ValueError` if not."""

    def once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out = dict(pairs)
        if len(out) != len(pairs):
            raise ValueError("a key is repeated")
        return out

    def finite(number: str) -> float:
        value = float(number)
        if not math.isfinite(value):
            raise ValueError("a number is not finite")
        return value

    def never(name: str) -> None:
        raise ValueError(f"{name} is not JSON")

    try:
        value = json.loads(text, object_pairs_hook=once, parse_float=finite, parse_constant=never)
        json.dumps(value, ensure_ascii=False).encode("utf-8")  # refuses a lone surrogate
    except RecursionError:
        raise ValueError("nested too deeply") from None
    return value


def too_deep(value: Any, limit: int) -> bool:
    """Is it nested more than `limit` levels? Looks no further than that."""
    if limit < 0:
        return True
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return any(too_deep(v, limit - 1) for v in items)


def parse_arguments(text: str, schema: dict[str, Any]) -> dict[str, Any]:
    if len(text.encode("utf-8", "replace")) > MAX_ARGUMENT_BYTES:
        raise McpDenied("the arguments are larger than 32 KiB")
    try:
        value = strict_json(text)
    except ValueError:
        raise McpDenied(
            "arguments must be one JSON object, with no key twice and only finite numbers"
        ) from None
    if not isinstance(value, dict):
        raise McpDenied("arguments must be one JSON object")
    if too_deep(value, MAX_DEPTH):
        raise McpDenied("the arguments are nested too deeply")
    known = schema.get("properties") or {}
    if any(k not in known for k in value):
        raise McpDenied("an argument is not one of the tool's: see mcp.tools for this tool")
    if missing := [k for k in schema.get("required") or [] if k not in value]:
        raise McpDenied(f"a required argument is missing: {', '.join(missing)[:200]}")
    return value


def argument_lines(value: Any, at: str = "") -> list[str]:
    """One line for every value, as JSON, with what cannot be seen shown as codes. A text of
    several lines is shown line by line, each as its own quoted piece after a `+` (A205)."""
    if isinstance(value, dict) and value:
        lines = []
        for key, item in value.items():
            name = key if _SIMPLE_KEY.fullmatch(key) else f"[{json.dumps(key)}]"
            dot = "." if at and name == key else ""
            lines += argument_lines(item, f"{at}{dot}{name}")
        return lines
    if isinstance(value, list) and value:
        return [line for i, item in enumerate(value) for line in argument_lines(item, f"{at}[{i}]")]
    if not at:
        return ["(no arguments)"]
    pieces = value.splitlines(keepends=True) if isinstance(value, str) else []
    first, *rest = [visible(json.dumps(p, ensure_ascii=False)) for p in pieces or [value]]
    return [f"| {at}: {first}", *(f"|     + {piece}" for piece in rest)]


def resolve_call(services: Services, service: str, tool: str, arguments: str) -> dict[str, str]:
    """What this call would be, from the saved connections: the facts the question shows and the
    tool compares again. `McpDenied` if it may not even be asked."""
    connection = services.get(service)
    if connection is None:
        raise McpDenied("no such connected service")
    saved = connection.tool(tool)
    if saved is None or not saved.ticked:
        raise McpDenied("no such tool, or the owner has not ticked it")
    value = parse_arguments(arguments, saved.input_schema)
    sent = json.dumps(value, ensure_ascii=False)
    if redact(sent) != sent:  # also the tokens of the services themselves
        raise McpDenied("an argument holds something that looks like a key or a saved token")
    return {
        "service": connection.service,
        "name": connection.name,
        "host": connection.host,
        "connection": connection.id,
        "signin": "your sign-in"
        if connection.signed_in
        else "your saved token"
        if connection.token
        else "no sign-in",
        "version": saved.fingerprint,
        "claim": saved.claim,
        "arguments": sent,
    }
