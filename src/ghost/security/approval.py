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

from ghost.platform import flush_console_input, stdin_is_console
from ghost.tools.base import CancelToken, RiskTier


def ops_hash(tool: str, ops: Sequence[str]) -> str:
    """SHA-256 of the canonical JSON of the resolved operation list."""
    canonical = json.dumps([tool, list(ops)], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


# A request with more lines than this is something to read (a document): it gets longer (9a).
LONG_LINES = 40
LONG_SECONDS = 600.0


def wait_seconds(request: ApprovalRequest, short: float, long: float = LONG_SECONDS) -> float:
    """How long the owner has for this question. No answer still means no."""
    return long if len(request.ops) > LONG_LINES else short


_DOCUMENT_TOOLS = ("fs.write_text", "fs.overwrite_text")


def reminder(request: ApprovalRequest) -> list[str]:
    """For a question so long that its first lines have scrolled away: those lines again (the
    warning, if any, and which file), to be shown next to where the answer is given (A180)."""
    if request.tool not in _DOCUMENT_TOOLS or len(request.ops) <= LONG_LINES:
        return []
    for i, line in enumerate(request.ops):
        if not line.startswith("WARNING: "):
            return list(request.ops[: i + 1])
    return []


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
    # Who asked, for the prompt only (the hash binds the operations, not the asker).
    source: str = ""
    # How many operations the question covers, for the prompt only (0: count the lines). The
    # lines can include a note that is not an operation (where a read is sent).
    operations: int = 0


def make_request(
    tool: str, risk: RiskTier, ops: Sequence[str], source: str = "", operations: int = 0
) -> ApprovalRequest:
    return ApprovalRequest(tool, risk, tuple(ops), ops_hash(tool, ops), source, operations)


@dataclass(frozen=True)
class ApprovalResult:
    approved: bool
    ops_hash: str  # the hash this answer was given for
    reason: str = ""
    # True when nobody could answer (timeout, no console, end of input): a deny, but not a "no".
    # The agent loop ends the task on it, because the owner is probably away.
    unattended: bool = False


class Approver(Protocol):
    def ask(self, request: ApprovalRequest) -> ApprovalResult: ...


def _no_flush() -> None:
    return None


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
        long_timeout: float = LONG_SECONDS,
        is_tty: Callable[[], bool] | None = None,
        cancel: CancelToken | None = None,
        flush: Callable[[], None] | None = None,
    ) -> None:
        self._flush = flush or (flush_console_input if stdin is None else _no_flush)
        self._stdin = stdin
        self._out = out
        self._timeout = timeout
        self._long = long_timeout
        self._is_console = is_tty or stdin_is_console
        self._cancel = cancel

    def ask(self, request: ApprovalRequest) -> ApprovalResult:
        stdin = self._stdin if self._stdin is not None else sys.stdin
        out = self._out if self._out is not None else sys.stderr

        def deny(why: str, unattended: bool = False) -> ApprovalResult:
            print(f"Denied: {why}", file=out)
            return ApprovalResult(False, request.ops_hash, why, unattended)

        if not self._is_console():
            return deny("stdin is not a terminal, so approval cannot be given", unattended=True)

        asker = f" requested by {printable(request.source)}" if request.source else ""
        print(
            f"\nApproval required{asker}: {printable(request.tool)} ({request.risk.name})",
            file=out,
        )
        for op in request.ops:
            print(f"  {printable(op)}", file=out)
        count = request.operations or len(request.ops)
        seconds = wait_seconds(request, self._timeout, self._long)
        for line in reminder(request):
            print(f"Again: {printable(line)}", file=out)
        question = f"Approve all {count} operations?" if count > 1 else "Approve?"
        print(f"{question} [y/N] (auto-deny in {seconds:.0f}s): ", end="", file=out, flush=True)
        try:
            # After the prompt is on screen and before we listen: anything typed earlier was
            # not an answer to this question. If it can't be discarded, nothing is approved.
            self._flush()
        except OSError as e:
            return deny(f"could not discard earlier keystrokes ({e})", unattended=True)

        answer: list[str] = []

        def read() -> None:
            try:
                answer.append(stdin.readline())
            except (OSError, ValueError):
                answer.append("")

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        end = time.monotonic() + seconds
        try:
            while reader.is_alive():
                if self._cancel is not None and self._cancel.cancelled:
                    return deny("cancelled")
                if time.monotonic() >= end:
                    return deny("timed out", unattended=True)
                reader.join(0.1)  # short slices so Ctrl+C is noticed on Windows
        except KeyboardInterrupt:
            return deny("interrupted")

        line = answer[0] if answer else ""
        if not line:
            if self._cancel is not None and self._cancel.cancelled:
                return deny("cancelled")  # Ctrl+C ended the read: not "nobody answered" (A24)
            return deny("no input (end of file)", unattended=True)
        if line.strip().lower() in {"y", "yes"}:
            return ApprovalResult(True, request.ops_hash)
        return deny("not approved")
