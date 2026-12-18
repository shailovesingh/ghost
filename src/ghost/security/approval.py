"""Human approval. The approval is bound to the exact list of operations by a hash."""

from __future__ import annotations

import hashlib
import json
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol, TextIO

from ghost.platform import stdin_is_console
from ghost.tools.base import CancelToken, RiskTier


def ops_hash(tool: str, ops: Sequence[str]) -> str:
    """SHA-256 of the canonical JSON of the resolved operation list."""
    canonical = json.dumps([tool, list(ops)], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def printable(text: str) -> str:
    """Escape everything a terminal could interpret (ESC, CR, bidi overrides, ...).

    Untrusted strings in a security prompt must be escaped like HTML output, otherwise a
    crafted path can redraw the prompt to show a different operation than the one that runs.
    """
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in text)


@dataclass(frozen=True)
class ApprovalRequest:
    tool: str
    risk: RiskTier
    ops: tuple[str, ...]
    ops_hash: str


def make_request(tool: str, risk: RiskTier, ops: Sequence[str]) -> ApprovalRequest:
    return ApprovalRequest(tool, risk, tuple(ops), ops_hash(tool, ops))


@dataclass(frozen=True)
class ApprovalResult:
    approved: bool
    ops_hash: str  # the hash this answer was given for
    reason: str = ""


class Approver(Protocol):
    def ask(self, request: ApprovalRequest) -> ApprovalResult: ...


class CliApprover:
    """Asks on the terminal. Everything except an explicit 'y' is a deny (decision D14).

    The prompt goes to stderr so stdout stays clean for JSON output. If stdin is not a real
    console it denies immediately: piped input, files and the Windows `NUL` device (which
    `isatty()` reports as a TTY) can never approve anything. `is_tty` replaces the console
    check in tests.
    """

    def __init__(
        self,
        *,
        stdin: TextIO | None = None,
        out: TextIO | None = None,
        timeout: float = 120.0,
        is_tty: Callable[[], bool] | None = None,
        cancel: CancelToken | None = None,
    ) -> None:
        self._stdin = stdin
        self._out = out
        self._timeout = timeout
        self._is_console = is_tty or stdin_is_console
        self._cancel = cancel

    def ask(self, request: ApprovalRequest) -> ApprovalResult:
        stdin = self._stdin if self._stdin is not None else sys.stdin
        out = self._out if self._out is not None else sys.stderr

        def deny(why: str) -> ApprovalResult:
            print(f"Denied: {why}", file=out)
            return ApprovalResult(False, request.ops_hash, why)

        if not self._is_console():
            return deny("stdin is not a terminal, so approval cannot be given")

        print(f"\nApproval required: {printable(request.tool)} ({request.risk.name})", file=out)
        for op in request.ops:
            print(f"  {printable(op)}", file=out)
        print(f"Approve? [y/N] (auto-deny in {self._timeout:.0f}s): ", end="", file=out, flush=True)

        answer: list[str] = []

        def read() -> None:
            try:
                answer.append(stdin.readline())
            except (OSError, ValueError):
                answer.append("")

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        end = time.monotonic() + self._timeout
        try:
            while reader.is_alive():
                if self._cancel is not None and self._cancel.cancelled:
                    return deny("cancelled")
                if time.monotonic() >= end:
                    return deny("timed out")
                reader.join(0.1)  # short slices so Ctrl+C is noticed on Windows
        except KeyboardInterrupt:
            return deny("interrupted")

        line = answer[0] if answer else ""
        if not line:
            return deny("no input (end of file)")
        if line.strip().lower() in {"y", "yes"}:
            return ApprovalResult(True, request.ops_hash)
        return deny("not approved")
