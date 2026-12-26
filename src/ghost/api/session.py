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
import secrets
import sqlite3
import threading
from collections.abc import Callable
from urllib.parse import urlsplit

from pydantic import BaseModel

from ghost import folders, undo
from ghost.agent.ending import _for_history
from ghost.agent.messages import EARLIER_CHARS, EARLIER_HEADER
from ghost.agent.record import (
    TEXT_TOOLS,
    ActionRecord,
    TaskResult,
    describe,
    format_report,
    shown,
)
from ghost.api.approver import TIMEOUT, WebApprover
from ghost.api.messages import (
    ActionLine,
    Answer,
    ApprovalClosedMsg,
    ApprovalMsg,
    ConnectionAdd,
    ConnectionConfirm,
    ConnectionMessage,
    ConnectionPendingMsg,
    ConnectionRemove,
    ConnectionTick,
    FolderAdd,
    FolderConfirm,
    FolderPendingMsg,
    FolderRemove,
    Message,
    NoticeMsg,
    ResultMsg,
    SigninAsk,
    SigninCancel,
    SigninConfirm,
    SigninPendingMsg,
    Start,
    StatusMsg,
    StepMsg,
    Stop,
    Summary,
    Undo,
    UndoneMsg,
    summarize,
)
from ghost.config import Settings
from ghost.executor import Executor
from ghost.log import add_secret
from ghost.security.approval import ApprovalRequest, printable, reminder
from ghost.services.catalogue import CATALOGUE
from ghost.services.client import token_shaped
from ghost.services.store import ServiceError, Services, own_url
from ghost.storage import AuditLog
from ghost.tools import default_registry
from ghost.tools.base import CancelToken, ToolError, ToolRegistry

log = logging.getLogger("ghost.ui")

REPLACED = 4001  # WebSocket close code: another page took over
MAX_TURNS = 5  # earlier tasks a reply is told about (D68)

# Runs one task to its end: (task text, its cancel token, the approver to use, where the step
# lines go; for a reply also `earlier=` and `private=`) -> the result, or None if the task could
# not even start (the reason is on the console). `ghost ui` builds the model and the executor in
# here, like `ghost do` does.
Launch = Callable[..., TaskResult | None]


def turn_text(registry: ToolRegistry, task: str, result: TaskResult) -> str:
    """What a later reply is told about one task: the request, how it ended, Ghost's own action
    lines (no written text, like the history) and the model's answer."""

    def line(a: ActionRecord) -> str:
        kept = _for_history(registry, a)
        args = kept.args if kept.tool in TEXT_TOOLS else shown(kept.args)  # a path stays whole
        return f"  ran: {printable(kept.tool)} {args} -> {kept.status}"

    lines = [f"- request: {shown(task, 300)}", f"  ended: {result.status}"]
    # The written files first (done ones before refused ones, newest first): `earlier_record` cuts
    # from the end, and a reply must be able to name them. Then the last other actions (A192).
    written = [a for a in reversed(result.actions) if a.tool in TEXT_TOOLS]
    written.sort(key=lambda a: a.status != "ok")
    lines += [line(a) for a in written]
    lines += [line(a) for a in [a for a in result.actions if a.tool not in TEXT_TOOLS][-8:]]
    if result.reason:
        lines.append(f"  reason: {shown(result.reason, 200)}")
    if result.summary:
        lines.append("  answer: " + printable(result.summary[:1200]))
    return "\n".join(lines)


def note_undone(turn: str, count: int) -> str:
    """Right after the request line: `earlier_record` cuts from the end (A303)."""
    request, _, rest = turn.partition("\n")
    return f"{request}\n  afterwards the owner took back {count} change(s) of this task\n{rest}"


def earlier_record(turns: list[str]) -> str:
    """The message of at most `EARLIER_CHARS` characters: newest first, older ones left out."""
    text = EARLIER_HEADER
    for i, turn in enumerate(reversed(turns)):
        if len(text) + len(turn) + 1 > EARLIER_CHARS:
            if i == 0:  # the newest is always there, cut if it must be
                text += "\n" + turn[: EARLIER_CHARS - len(text) - 1]
            break
        text += "\n" + turn
    return text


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
    def __init__(
        self,
        summary: Summary,
        launch: Launch,
        *,
        approval_timeout: float = TIMEOUT,
        settings: Settings | None = None,  # with it, the status is current and folders change
        services: Services | None = None,  # tests: fake servers
    ):
        self._summary, self._launch, self._timeout = summary, launch, approval_timeout
        self._settings = settings
        self._services = services or (Services(settings.data_dir) if settings else None)
        self._connecting = False
        self._signin: tuple[str, CancelToken] | None = None  # (name, cancel) of the open one
        self._pending_signin: tuple[str, str] | None = None  # (id, service) awaiting a confirm
        self._pending_server: tuple[str, str] | None = None  # (id, address) awaiting a confirm
        self._pending: tuple[str, str] | None = None  # (id, resolved folder) awaiting a confirm
        self.page: Page | None = None
        self._lock = threading.Lock()
        self._running = False
        self._cancel: CancelToken | None = None
        self._approver: WebApprover | None = None
        self._thread: threading.Thread | None = None
        # The chat (D68): the last `MAX_TURNS` tasks, in memory only, and whether one of them
        # read private data (a reply then starts with the D29 mark).
        self._turns: list[str] = []
        self._turn_ids: list[str | None] = []  # the task of each of `_turns`
        self._private = False
        self._registry = default_registry()

    # -- the page ----------------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._running

    def status(self) -> StatusMsg:
        summary = self._summary
        if self._settings:
            try:  # one odd file must not leave the page at "Connecting..." (A219)
                summary = summarize(self._settings)
            except Exception as e:
                log.warning("the settings could not be read: %s", type(e).__name__)
        signing = self._signin
        return StatusMsg(
            running=self._running,
            connecting=self._connecting,
            signing_in=signing[0] if signing else "",
            settings=summary,
        )

    def attach(self, page: Page) -> None:
        """This page is the one page now. The old one is told, and closed.

        Under the lock, like the end of a task and the opening and closing of a question: the
        page's first messages (status, the open question) are one moment, so a task that ends or
        a question that closes meanwhile reaches it before or after them, never in between (A124).
        """
        with self._lock:
            old, self.page = self.page, page
            self._pending = self._pending_server = self._pending_signin = None  # not this page's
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

    def handle(self, page: Page, msg: Message) -> None:
        """A message from the page. Only the current page is heard."""
        if page is not self.page:
            return
        if isinstance(msg, Start):
            self._start(msg.task, msg.follow_up)
        elif isinstance(msg, Answer):
            approver = self._approver
            if approver is None or not approver.answer(msg.id, msg.ops_hash, msg.approve):
                log.warning("ui: an answer was not accepted")
        elif isinstance(msg, FolderAdd | FolderConfirm | FolderRemove):
            self._folders(msg)
        elif isinstance(msg, ConnectionMessage):
            self._connections(msg)
        elif isinstance(msg, Stop):
            self.stop()
        elif isinstance(msg, Undo):
            self._undo(msg.task_id)

    # -- folders (D64): the owner's, never a tool's ----------------------------------------

    def _folders(self, msg: FolderAdd | FolderConfirm | FolderRemove) -> None:
        with self._lock:
            settings = self._settings
            if settings is None:
                self.emit(NoticeMsg(text="Folders cannot be changed here."))
                return
            if self._running:
                self.emit(NoticeMsg(text="A task is running: change folders when it has ended."))
                return
            pending, self._pending = self._pending, None  # an id is good for one message
            try:
                if isinstance(msg, FolderAdd):
                    real = str(folders.resolve_new(settings, msg.path))
                    self._pending = (secrets.token_hex(8), real)
                    self.emit(FolderPendingMsg(id=self._pending[0], path=real))
                    return
                audit = AuditLog(settings.data_dir / "ghost.db", settings.secret_values())
                if isinstance(msg, FolderConfirm):
                    if pending is None or msg.id != pending[0]:
                        self.emit(NoticeMsg(text="There is no such folder waiting. Add it again."))
                        return
                    folders.add(settings, pending[1], audit, caller="ui")
                else:
                    folders.remove(settings, msg.path, audit, caller="ui")
            except folders.FolderError as e:
                self.emit(NoticeMsg(text=printable(str(e))))
                return
            except (sqlite3.Error, OSError) as e:  # A177: say it, keep the connection
                log.warning("the folders could not be changed", exc_info=True)
                self.emit(
                    NoticeMsg(
                        text=f"The folders could not be changed ({type(e).__name__}). "
                        "Check the list in Settings."
                    )
                )
            self.emit(self.status())

    # -- connected services: the owner's, never a tool's -----------------------------------

    def _connections(self, msg: ConnectionMessage) -> None:
        if isinstance(msg, ConnectionAdd | ConnectionConfirm) and token_shaped(msg.token.strip()):
            add_secret(msg.token.strip())  # before anything can log or echo it
        with self._lock:
            settings, services = self._settings, self._services
            if settings is None or services is None:
                self.emit(NoticeMsg(text="Connections cannot be changed here."))
                return
            if isinstance(msg, SigninCancel):
                self._pending_signin = None
                if self._signin:
                    self._signin[1].cancel()
                return
            if self._running or self._connecting or self._signin:
                self.emit(NoticeMsg(text="Busy: change connections when this has ended."))
                return
            pending, self._pending_server = self._pending_server, None  # good for one message
            asked, self._pending_signin = self._pending_signin, None
            try:
                if isinstance(msg, SigninAsk):
                    known = CATALOGUE.get(msg.service)
                    if known is None or known.signin is None:
                        self.emit(NoticeMsg(text="There is no sign-in for that."))
                        return
                    self._pending_signin = (secrets.token_hex(8), known.id)
                    self.emit(
                        SigninPendingMsg(
                            id=self._pending_signin[0],
                            name=known.name,
                            host=urlsplit(known.url).netloc,
                            sign_in_host=urlsplit(known.signin.issuer).netloc,
                        )
                    )
                    return
                if isinstance(msg, SigninConfirm):
                    if asked is None or msg.id != asked[0]:
                        self.emit(NoticeMsg(text="There is no such sign-in waiting. Try again."))
                        return
                    cancel = CancelToken()
                    self._signin = (CATALOGUE[asked[1]].name, cancel)
                    self.emit(self.status())
                    # it waits for the owner and the network: not on the server's loop
                    threading.Thread(
                        target=self._sign_in,
                        args=(services, settings, asked[1], cancel),
                        name="ghost-ui-sign-in",
                        daemon=True,
                    ).start()
                    return
                if isinstance(msg, ConnectionAdd | ConnectionConfirm):
                    if isinstance(msg, ConnectionConfirm):
                        if pending is None or msg.id != pending[0]:
                            text = "There is no such server waiting. Add it again."
                            self.emit(NoticeMsg(text=text))
                            return
                        target = pending[1]
                    elif msg.target in CATALOGUE:
                        target = msg.target
                    else:  # their own server: show the host first
                        url, host = own_url(msg.target)
                        self._pending_server = (secrets.token_hex(8), url)
                        pid = self._pending_server[0]
                        self.emit(ConnectionPendingMsg(id=pid, host=host, url=url))
                        return
                    self._connecting = True
                    self.emit(self.status())
                    # the list of tools is fetched over the network: not on the server's loop
                    threading.Thread(
                        target=self._connect,
                        args=(services, settings, target, msg.token),
                        name="ghost-ui-connect",
                        daemon=True,
                    ).start()
                    return
                if isinstance(msg, ConnectionRemove) and any(
                    c.service == msg.service and c.signed_in for c in services.all()
                ):  # the service is asked to cancel the sign-in: over the network
                    self._connecting = True
                    self.emit(self.status())
                    threading.Thread(
                        target=self._disconnect,
                        args=(services, settings, msg.service),
                        name="ghost-ui-disconnect",
                        daemon=True,
                    ).start()
                    return
                audit = AuditLog(settings.data_dir / "ghost.db", settings.secret_values())
                if isinstance(msg, ConnectionTick):
                    services.tick(msg.service, msg.tool, msg.version, msg.on, audit, caller="ui")
                else:
                    gone, _ = services.disconnect(msg.service, audit, caller="ui")
                    if gone.token:
                        text = f"Disconnected. Delete the token at {gone.name} too."
                        self.emit(NoticeMsg(text=printable(text)))
            except ServiceError as e:
                self.emit(NoticeMsg(text=printable(str(e))))
            except (sqlite3.Error, OSError) as e:
                log.warning("the connections could not be changed", exc_info=True)
                text = f"The connections could not be changed ({type(e).__name__})."
                self.emit(NoticeMsg(text=text))
            self.emit(self.status())

    def _sign_in(
        self, services: Services, settings: Settings, service: str, cancel: CancelToken
    ) -> None:
        def check() -> None:
            if cancel.cancelled:
                raise ToolError("the sign-in was cancelled")

        notice = ""
        try:
            audit = AuditLog(settings.data_dir / "ghost.db", settings.secret_values())
            notice = services.sign_in(service, audit, caller="ui", check=check).note
        except (ServiceError, ToolError) as e:
            notice = str(e)
        except Exception as e:  # never its text: it could quote a token or the code
            log.warning("signing in failed: %s", type(e).__name__)
            notice = f"Not connected ({type(e).__name__})."
        finally:
            with self._lock:
                self._signin = None
                if notice:
                    self.emit(NoticeMsg(text=printable(notice)))
                self.emit(self.status())

    def _disconnect(self, services: Services, settings: Settings, service: str) -> None:
        notice = ""
        try:
            audit = AuditLog(settings.data_dir / "ghost.db", settings.secret_values())
            gone, revoked = services.disconnect(service, audit, caller="ui")
            if not revoked:
                notice = (
                    f"Disconnected, but {gone.name} did not confirm that it cancelled the "
                    f"access: remove Ghost in the settings of {gone.name}."
                )
        except ServiceError as e:
            notice = str(e)
        except Exception as e:
            log.warning("disconnecting failed: %s", type(e).__name__)
            notice = f"The connections could not be changed ({type(e).__name__})."
        finally:
            with self._lock:
                self._connecting = False
                if notice:
                    self.emit(NoticeMsg(text=printable(notice)))
                self.emit(self.status())

    def _connect(self, services: Services, settings: Settings, target: str, token: str) -> None:
        notice = ""
        try:
            audit = AuditLog(settings.data_dir / "ghost.db", settings.secret_values())
            notice = services.connect(target, token, audit, caller="ui").note
        except ServiceError as e:
            notice = str(e)
        except Exception as e:  # never its text: it could quote the token
            log.warning("connecting failed: %s", type(e).__name__)
            notice = f"Not connected ({type(e).__name__})."
        finally:
            with self._lock:
                self._connecting = False
                if notice:
                    self.emit(NoticeMsg(text=printable(notice)))
                self.emit(self.status())

    # -- the task ----------------------------------------------------------------------

    def _start(self, task: str, follow_up: bool) -> None:
        with self._lock:
            if self._running:
                self.emit(NoticeMsg(text="A task is already running."))
                return
            if self._connecting:
                self.emit(NoticeMsg(text="Not started: a service is being connected. Try again."))
                self.emit(self.status())
                return
            cancel = CancelToken()
            self._pending = self._pending_signin = None
            if self._signin:  # a task closes an open sign-in
                self._signin[1].cancel()
            if not follow_up:  # a new chat: nothing earlier, no mark
                self._turns, self._turn_ids, self._private = [], [], False
            status = self.status()
            if outside := folders.named_outside(task, status.settings.allowed_roots):
                self.emit(
                    NoticeMsg(
                        text=f"Not started: {printable(outside)} is not in one of your folders. "
                        "Add the folder in Settings, then start again."
                    )
                )
                self.emit(status)  # the page shows the task as ended, with that reason
                return
            extra = {}
            if self._turns:
                extra = {"earlier": earlier_record(self._turns), "private": self._private}
            approver = WebApprover(
                cancel, self._approval_open, self._approval_closed, timeout=self._timeout
            )
            self._running, self._cancel, self._approver = True, cancel, approver
            self.emit(self.status())
            self._thread = threading.Thread(
                target=self._work,
                args=(task, cancel, approver, extra),
                name="ghost-ui-task",
                daemon=True,
            )
            self._thread.start()

    def _work(
        self, task: str, cancel: CancelToken, approver: WebApprover, extra: dict[str, object]
    ) -> None:
        lines = _Lines(lambda line: self.emit(StepMsg(line=line)))
        result: TaskResult | None = None
        try:
            result = self._launch(task, cancel, approver, lines, **extra)
        except Exception:
            log.exception("ui task failed")
        finally:
            lines.finish()
            # One step: the result is queued and the next `start` is allowed, so a page that
            # starts again at once cannot see its new steps before this result.
            with self._lock:
                if result is not None:
                    turn = turn_text(self._registry, task, result)
                    self._turns = [*self._turns, turn][-MAX_TURNS:]
                    self._turn_ids = [*self._turn_ids, result.task_id][-MAX_TURNS:]
                    self._private = self._private or result.private
                    msg = _result_message(result, self._private)
                    if self._settings and result.task_id:
                        msg.changed = undo.has_changes(self._settings.data_dir, result.task_id)
                    self.emit(msg)
                else:
                    self.emit(NoticeMsg(text="The task could not run. The console says why."))
                self._running, self._cancel, self._approver = False, None, None
                self.emit(self.status())

    # -- undo (D82): the owner's, never a tool's -------------------------------------------

    def _undo(self, task_id: str) -> None:
        with self._lock:
            if self._settings is None:
                self.emit(NoticeMsg(text="Nothing can be undone here."))
                return
            if self._running or self._connecting:
                self.emit(NoticeMsg(text="Busy: undo when this has ended."))
                return
            cancel = CancelToken()
            approver = WebApprover(
                cancel, self._approval_open, self._approval_closed, timeout=self._timeout
            )
            self._pending = self._pending_signin = None
            self._running, self._cancel, self._approver = True, cancel, approver
            self.emit(self.status())
            self._thread = threading.Thread(
                target=self._take_back,
                args=(self._settings, task_id, cancel, approver),
                name="ghost-ui-undo",
                daemon=True,
            )
            self._thread.start()

    def _take_back(
        self, settings: Settings, task_id: str, cancel: CancelToken, approver: WebApprover
    ) -> None:
        """One call of `undo.apply` through the executor, asked in the page."""
        ok, lines, count = False, ["Undo could not run. The console says why."], 0
        try:
            audit = AuditLog(settings.data_dir / "ghost.db", settings.secret_values())
            executor = Executor(self._registry, settings, audit, approver, cancel=cancel)
            try:
                obs = executor.execute("undo.apply", {"task": task_id}, caller="ui")
            finally:
                executor.end_task()
            result = obs.data or {}
            if "undone" in result:
                ok = obs.ok
                count = result["undone"]
                lines = [obs.error] if obs.status == "cancelled" and obs.error else []
                lines.append(f"Took back {count} change(s).")
                lines += result["left_alone"] + [f"FAILED: {f}" for f in result["failed"]]
                lines += [result["advice"]] if result["advice"] else []
            else:
                lines = [obs.error or obs.status]
        except Exception:
            log.exception("ui undo failed")
        finally:
            with self._lock:
                if count and task_id in self._turn_ids:  # A299: a reply must know of it
                    i = self._turn_ids.index(task_id)
                    self._turns[i] = note_undone(self._turns[i], count)
                changed = undo.has_changes(settings.data_dir, task_id)
                self.emit(
                    UndoneMsg(
                        task_id=task_id,
                        ok=ok,
                        lines=[printable(line) for line in lines],
                        changed=changed,
                    )
                )
                self._running, self._cancel, self._approver = False, None, None
                self.emit(self.status())

    def stop(self) -> None:
        cancel = self._cancel
        if cancel is not None:
            cancel.cancel()

    def shutdown(self, wait: float = 20.0) -> None:
        """The server is ending (Ctrl+C): stop the task and give it time to clean up."""
        if signing := self._signin:
            signing[1].cancel()
        self.stop()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(wait)

    # -- approvals ---------------------------------------------------------------------

    def _send_approval(self, request: ApprovalRequest, request_id: str, seconds: float) -> None:
        total = self._approver.seconds_for(request) if self._approver else seconds
        self.emit(
            ApprovalMsg(
                id=request_id,
                tool=printable(request.tool),
                risk=request.risk.name,
                source=printable(request.source),
                lines=[printable(op) for op in request.ops],
                reminder=[printable(op) for op in reminder(request)],
                operations=request.operations or len(request.ops),
                ops_hash=request.ops_hash,
                seconds_left=int(seconds + 0.5),
                total_seconds=int(total + 0.5),
            )
        )

    def _approval_open(self, request: ApprovalRequest, request_id: str, seconds: float) -> None:
        with self._lock:  # the approver holds no lock of its own while it calls this
            self._send_approval(request, request_id, seconds)

    def _approval_closed(self, request_id: str, reason: str) -> None:
        with self._lock:
            self.emit(ApprovalClosedMsg(id=request_id, reason=reason))


def _result_message(r: TaskResult, private: bool) -> ResultMsg:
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
        private=private,
        actions=[line(a) for a in r.actions],
    )
