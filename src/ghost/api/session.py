"""The one UI session: the connected page, and the one task that may run (decision D48).

The task is the existing `run_task`, run on a worker thread. Its step lines (what `ghost do`
prints) become `step` messages; its approvals are asked in the page through a `WebApprover`; its
Stop is the task's own `CancelToken`. This module knows nothing about HTTP: the server hands it
parsed messages and a `Page` to write to.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from collections.abc import Callable
from typing import TextIO

from pydantic import BaseModel

from ghost.agent.record import ActionRecord, TaskResult, describe, format_report
from ghost.api.approver import TIMEOUT, WebApprover
from ghost.api.messages import (
    ActionLine,
    Answer,
    ApprovalClosedMsg,
    ApprovalMsg,
    NoticeMsg,
    ResultMsg,
    Start,
    StatusMsg,
    StepMsg,
    Stop,
    Summary,
)
from ghost.security.approval import ApprovalRequest, Approver, printable
from ghost.tools.base import CancelToken

log = logging.getLogger("ghost.ui")

REPLACED = 4001  # WebSocket close code: another page took over

# Runs one task to its end: (task text, its cancel token, the approver to use, where the step
# lines go) -> the result, or None if the task could not even start (the reason is on the
# console). `ghost ui` builds the model and the executor in here, like `ghost do` does.
Launch = Callable[[str, CancelToken, Approver, TextIO], TaskResult | None]


class Page:
    """One connected browser page. `send` may be called from any thread."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        # ponytail: unbounded. A task makes a few dozen small messages (15 model calls at most).
        self.queue: asyncio.Queue[str | int] = asyncio.Queue()

    def send(self, msg: BaseModel) -> None:
        self._put(msg.model_dump_json())

    def close(self, code: int) -> None:
        self._put(code)

    def _put(self, item: str | int) -> None:
        with contextlib.suppress(RuntimeError):  # the server's loop is already gone
            self.loop.call_soon_threadsafe(self.queue.put_nowait, item)

    async def pump(self, websocket) -> None:  # a starlette WebSocket
        """Write what was queued, in order, until a close code comes."""
        while True:
            item = await self.queue.get()
            if isinstance(item, int):
                await websocket.close(code=item)
                return
            await websocket.send_text(item)


class _Lines:
    """The `out` of `run_task`: whole lines, escaped, as step messages."""

    def __init__(self, emit: Callable[[str], None]) -> None:
        self._emit, self._partial = emit, ""

    def write(self, text: str) -> int:
        self._partial += text
        *lines, self._partial = self._partial.split("\n")
        for line in lines:
            self._emit(printable(line))
        return len(text)

    def flush(self) -> None:
        pass

    def finish(self) -> None:
        if self._partial:
            self._emit(printable(self._partial))
            self._partial = ""


class UiSession:
    def __init__(self, summary: Summary, launch: Launch, *, approval_timeout: float = TIMEOUT):
        self._summary, self._launch, self._timeout = summary, launch, approval_timeout
        self.page: Page | None = None
        self._lock = threading.Lock()
        self._running = False
        self._cancel: CancelToken | None = None
        self._approver: WebApprover | None = None
        self._thread: threading.Thread | None = None

    # -- the page ----------------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._running

    def status(self) -> StatusMsg:
        return StatusMsg(running=self._running, settings=self._summary)

    def attach(self, page: Page) -> None:
        """This page is the one page now. The old one is told, and closed.

        Under the lock, like the end of a task and the opening and closing of a question: the
        page's first messages (status, the open question) are one moment, so a task that ends or
        a question that closes meanwhile reaches it before or after them, never in between (A124).
        """
        with self._lock:
            old, self.page = self.page, page
            if old is not None:
                old.send(NoticeMsg(text="Another page took over this Ghost session."))
                old.close(REPLACED)
            page.send(self.status())
            approver = self._approver
            pending = approver.current() if approver else None
            if pending is not None:  # a question that is still open belongs to the new page
                self._send_approval(*pending)

    def detach(self, page: Page) -> None:
        if self.page is page:
            self.page = None

    def emit(self, msg: BaseModel) -> None:
        page = self.page
        if page is not None:
            page.send(msg)

    def handle(self, page: Page, msg: Start | Answer | Stop) -> None:
        """A message from the page. Only the current page is heard."""
        if page is not self.page:
            return
        if isinstance(msg, Start):
            self._start(msg.task)
        elif isinstance(msg, Answer):
            approver = self._approver
            if approver is None or not approver.answer(msg.id, msg.ops_hash, msg.approve):
                log.warning("ui: an answer was not accepted")
        else:
            self.stop()

    # -- the task ----------------------------------------------------------------------

    def _start(self, task: str) -> None:
        with self._lock:
            if self._running:
                self.emit(NoticeMsg(text="A task is already running."))
                return
            cancel = CancelToken()
            approver = WebApprover(
                cancel, self._approval_open, self._approval_closed, timeout=self._timeout
            )
            self._running, self._cancel, self._approver = True, cancel, approver
            self.emit(self.status())
            self._thread = threading.Thread(
                target=self._work, args=(task, cancel, approver), name="ghost-ui-task", daemon=True
            )
            self._thread.start()

    def _work(self, task: str, cancel: CancelToken, approver: WebApprover) -> None:
        lines = _Lines(lambda line: self.emit(StepMsg(line=line)))
        result: TaskResult | None = None
        try:
            result = self._launch(task, cancel, approver, lines)
        except Exception:
            log.exception("ui task failed")
        finally:
            lines.finish()
            # One step: the result is queued and the next `start` is allowed, so a page that
            # starts again at once cannot see its new steps before this result.
            with self._lock:
                if result is not None:
                    self.emit(_result_message(result))
                else:
                    self.emit(NoticeMsg(text="The task could not run. The console says why."))
                self._running, self._cancel, self._approver = False, None, None
                self.emit(self.status())

    def stop(self) -> None:
        cancel = self._cancel
        if cancel is not None:
            cancel.cancel()

    def shutdown(self, wait: float = 20.0) -> None:
        """The server is ending (Ctrl+C): stop the task and give it time to clean up."""
        self.stop()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(wait)

    # -- approvals ---------------------------------------------------------------------

    def _send_approval(self, request: ApprovalRequest, request_id: str, seconds: float) -> None:
        self.emit(
            ApprovalMsg(
                id=request_id,
                tool=printable(request.tool),
                risk=request.risk.name,
                source=printable(request.source),
                lines=[printable(op) for op in request.ops],
                operations=request.operations or len(request.ops),
                ops_hash=request.ops_hash,
                seconds_left=int(seconds + 0.5),
            )
        )

    def _approval_open(self, request: ApprovalRequest, request_id: str, seconds: float) -> None:
        with self._lock:  # the approver holds no lock of its own while it calls this
            self._send_approval(request, request_id, seconds)

    def _approval_closed(self, request_id: str, reason: str) -> None:
        with self._lock:
            self.emit(ApprovalClosedMsg(id=request_id, reason=reason))


def _result_message(r: TaskResult) -> ResultMsg:
    def line(a: ActionRecord) -> ActionLine:
        status = describe(a) if a.status != "skipped" else "not run: " + (a.error or "")
        return ActionLine(n=a.n, tool=printable(a.tool), args=a.args, status=status)

    return ResultMsg(
        report=format_report(r),
        outcome=r.status,
        exit_code=r.exit_code,
        reason=printable(r.reason),
        resumable=r.resumable,
        task_id=r.task_id,
        actions=[line(a) for a in r.actions],
    )
