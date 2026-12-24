"""An approver that asks in the UI page instead of on the console (decision D47).

Same contract as `CliApprover`: one question at a time, 120 s (600 s for a long one) and then a
deny that says nobody answered (`unattended`), Stop (the cancel token) ends the wait, and an answer
counts only for the hash of what was shown. The page's
answer is accepted for the one open request, once; a stale,
second or wrong one is refused.
"""

from __future__ import annotations

import hmac
import logging
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from ghost.security.approval import (
    LONG_SECONDS,
    ApprovalRequest,
    ApprovalResult,
    wait_seconds,
)
from ghost.tools.base import CancelToken

log = logging.getLogger("ghost.ui")

TIMEOUT = 120.0  # the console prompt's limit too
_SLICE = 0.1  # how often a wait looks at Stop and the clock


@dataclass
class _Open:
    request: ApprovalRequest
    id: str
    deadline: float
    event: threading.Event = field(default_factory=threading.Event)
    result: ApprovalResult | None = None  # set once, by whoever resolves it first


class WebApprover:
    """`on_open(request, id, seconds)` and `on_close(id, reason)` tell the page; they are called
    on the task's thread and must not block. `reason` is one of approved, denied, timed out,
    cancelled."""

    def __init__(
        self,
        cancel: CancelToken,
        on_open: Callable[[ApprovalRequest, str, float], None],
        on_close: Callable[[str, str], None],
        *,
        timeout: float = TIMEOUT,
        long_timeout: float = LONG_SECONDS,
    ) -> None:
        self._cancel, self._on_open, self._on_close = cancel, on_open, on_close
        self._timeout, self._long = timeout, long_timeout
        self._lock = threading.Lock()
        self._open: _Open | None = None

    def seconds_for(self, request: ApprovalRequest) -> float:
        return wait_seconds(request, self._timeout, self._long)

    # -- the task's side ----------------------------------------------------------------

    def ask(self, request: ApprovalRequest) -> ApprovalResult:
        seconds = self.seconds_for(request)
        opened = _Open(request, secrets.token_hex(8), time.monotonic() + seconds)
        with self._lock:
            if self._open is not None:  # the graph asks one question at a time: never expected
                return ApprovalResult(False, request.ops_hash, "another question is open")
            self._open = opened
        try:
            self._on_open(request, opened.id, seconds)
            while not opened.event.wait(_SLICE):
                if self._cancel.cancelled:
                    self._resolve(opened, ApprovalResult(False, request.ops_hash, "cancelled"))
                elif time.monotonic() >= opened.deadline:
                    self._resolve(
                        opened, ApprovalResult(False, request.ops_hash, "timed out", True)
                    )
        finally:
            # whatever ended the wait (even an error), it is settled once, the first way wins
            self._resolve(opened, ApprovalResult(False, request.ops_hash, "cancelled"))
            with self._lock:  # from here on an answer for it is refused
                self._open = None
            result = opened.result
            self._on_close(opened.id, _reason(result))
        return result

    def _resolve(self, opened: _Open, result: ApprovalResult) -> bool:
        """The first resolution wins: an answer and the timeout cannot both count."""
        with self._lock:
            if opened.result is not None:
                return False
            opened.result = result
        opened.event.set()
        return True

    # -- the page's side ----------------------------------------------------------------

    def current(self) -> tuple[ApprovalRequest, str, float] | None:
        """The open question (request, id, seconds left), for a page that connects meanwhile."""
        with self._lock:
            o = self._open
            if o is None or o.result is not None:
                return None
            return o.request, o.id, max(0.0, o.deadline - time.monotonic())

    def answer(self, request_id: str, ops_hash: str, approve: bool) -> bool:
        """The owner's click. True only if it settled the open question."""
        with self._lock:
            o = self._open
        if o is None or o.result is not None or not _same(request_id, o.id):
            log.warning("ui answer refused: no such open question")
            return False
        if not _same(ops_hash, o.request.ops_hash):
            # An answer for this question that names other operations: not what was shown. It
            # ends the question as a denial (the executor audits it), it never approves.
            log.warning("ui answer refused: wrong hash; the question is denied")
            self._resolve(
                o, ApprovalResult(False, o.request.ops_hash, "answer for other operations")
            )
            return False
        result = (
            ApprovalResult(True, o.request.ops_hash)
            if approve
            else ApprovalResult(False, o.request.ops_hash, "not approved")
        )
        return self._resolve(o, result)


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def _reason(result: ApprovalResult) -> str:
    if result.approved:
        return "approved"
    if result.reason == "cancelled":
        return "cancelled"
    return "timed out" if result.unattended else "denied"
