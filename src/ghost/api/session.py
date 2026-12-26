"""The one UI session: the connected page, and the one task that may run (decision D48).

The task is the existing `run_task`, run on a worker thread. Its step lines (what `ghost do`
prints) become `step` messages; its approvals are asked in the page through a `WebApprover`; its
Stop is the task's own `CancelToken`. This module knows nothing about HTTP: the server hands it
parsed messages and a `Page` to write to.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import sqlite3
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import IO
from urllib.parse import urlsplit

from pydantic import BaseModel

from ghost import folders, schedules, undo
from ghost.agent.ending import SUMMARY_NOT_KEPT, _for_history, may_hold_content
from ghost.agent.errors import CannotResume
from ghost.agent.messages import EARLIER_CHARS, EARLIER_HEADER
from ghost.agent.record import (
    TEXT_TOOLS,
    ActionRecord,
    TaskResult,
    describe,
    format_report,
    shown,
)
from ghost.agent.store import TaskStore, forget_tasks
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
    DeleteTask,
    FolderAdd,
    FolderConfirm,
    FolderPendingMsg,
    FolderRemove,
    ListsMsg,
    Message,
    NoticeMsg,
    ResultMsg,
    Resume,
    RunInfo,
    ScheduleAdd,
    ScheduleDelete,
    ScheduleInfo,
    ScheduleMessage,
    ScheduleRun,
    ScheduleSet,
    SigninAsk,
    SigninCancel,
    SigninConfirm,
    SigninPendingMsg,
    Start,
    StartedMsg,
    StatusMsg,
    StepMsg,
    Stop,
    Summary,
    Undo,
    UndoneMsg,
    WaitingTask,
    summarize,
)
from ghost.config import Settings
from ghost.executor import Executor
from ghost.log import add_secret
from ghost.platform import try_lock_file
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
_NOT_HERE = "Another `ghost ui` is running: schedules run and are changed there."
_WAITS = "Its last run still waits for you: resume or delete it first."

# Runs one task to its end: (task text, its cancel token, the approver to use, where the step
# lines go; for a reply also `earlier=` and `private=`) -> the result, or None if the task could
# not even start (the reason is on the console). With `resume=<task id>` it continues that saved
# task instead, and may raise `CannotResume`. `ghost ui` builds the model and the executor in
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
        clock: Callable[[], datetime] = datetime.now,  # local time, for the schedules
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
        self._store = TaskStore(settings.data_dir) if settings else None
        self._clock = clock
        self._leader: IO[bytes] | None = None  # the lock: this Ghost runs the schedules
        self._started: StartedMsg | None = None  # of the running task, for a new page
        self._of = ""  # the schedule whose run is running
        self._lists_sent = ""
        self.closing = False  # the server is ending: no run is started any more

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
            if self._started is not None:  # before the status, which would guess
                page.send(self._started)
            page.send(self.status())
            approver = self._approver
            pending = approver.current() if approver else None
            if pending is not None:  # a question that is still open belongs to the new page
                self._send_approval(*pending)
            self._lists(always=True)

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
        elif isinstance(msg, Resume):
            self._resume(msg.task_id)
        elif isinstance(msg, DeleteTask):
            self._delete_task(msg.task_id)
        elif isinstance(msg, ScheduleMessage):
            self._schedule(msg)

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
            self._close_dialogs()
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
            self._run(task, extra)

    def _close_dialogs(self) -> None:
        self._pending = self._pending_signin = None
        if self._signin:  # a task closes an open sign-in
            self._signin[1].cancel()

    def _run(
        self,
        task: str,
        extra: dict[str, object],
        started: StartedMsg | None = None,
        schedule: str = "",
    ) -> None:
        """Start one task on the worker thread (the lock is held, nothing else runs)."""
        cancel = CancelToken()
        approver = WebApprover(
            cancel, self._approval_open, self._approval_closed, timeout=self._timeout
        )
        self._running, self._cancel, self._approver = True, cancel, approver
        self._started, self._of = started, schedule
        if started is not None:
            self.emit(started)
        self.emit(self.status())
        self._thread = threading.Thread(
            target=self._work,
            args=(task, cancel, approver, extra, started, schedule),
            name="ghost-ui-task",
            daemon=True,
        )
        self._thread.start()

    def _work(
        self,
        task: str,
        cancel: CancelToken,
        approver: WebApprover,
        extra: dict[str, object],
        started: StartedMsg | None,
        schedule: str,
    ) -> None:
        lines = _Lines(lambda line: self.emit(StepMsg(line=line)))
        result: TaskResult | None = None
        problem = "The task could not run. The console says why."
        try:
            result = self._launch(task, cancel, approver, lines, **extra)
        except CannotResume as e:
            problem = printable(f"Cannot resume: {e}")
        except Exception:
            log.exception("ui task failed")
        finally:
            # One step: the result is queued and the next `start` is allowed, so a page that
            # starts again at once cannot see its new steps before this result.
            with self._lock:
                try:
                    lines.finish()
                    if result is not None:
                        private = result.private
                        # a scheduled run, or a resume of a task of another chat, is a chat of
                        # its own: it changes nothing the server holds about the open one
                        if started is None:
                            turn = turn_text(self._registry, task, result)
                            self._turns = [*self._turns, turn][-MAX_TURNS:]
                            self._turn_ids = [*self._turn_ids, result.task_id][-MAX_TURNS:]
                        elif started.in_chat:
                            i = self._turn_ids.index(started.task_id)
                            self._turns[i] = turn_text(self._registry, task, result)
                        if started is None or started.in_chat:
                            self._private = private = self._private or result.private
                        msg = _result_message(result, private)
                        if self._settings and result.task_id:
                            msg.changed = undo.has_changes(self._settings.data_dir, result.task_id)
                        self.emit(msg)
                    else:
                        self.emit(NoticeMsg(text=problem))
                    if schedule or (started is not None and started.task_id):
                        self._keep_result(schedule, started.task_id if started else "", result)
                finally:  # nothing above may leave the session "running" for good (A319)
                    self._running, self._cancel, self._approver = False, None, None
                    self._started, self._of = None, ""
                    self._lists()
                    self.emit(self.status())

    # -- saved tasks and schedules: the owner's, never a tool's ----------------------------

    def _busy(self) -> str:
        if self._running:
            return "A task is already running."
        if self._connecting or self._signin:
            return "Not started: a service is being connected. Try again."
        return ""

    def _resume(self, task_id: str) -> None:
        with self._lock:
            if busy := self._busy():
                self.emit(NoticeMsg(text=busy))
                self.emit(self.status())
                return
            try:  # only a task of Ghost's own list, and only by its id
                row = self._store.get(task_id) if self._store else None
            except sqlite3.Error:
                log.warning("the list of saved tasks could not be read", exc_info=True)
                row = None
            if row is None:
                self.emit(NoticeMsg(text="There is no saved task with that id."))
                self._lists()
                return
            self._close_dialogs()
            task = row.task or row.title
            started = StartedMsg(
                task_id=task_id,
                text=printable(task),
                kind="resumed",
                in_chat=task_id in self._turn_ids,
            )
            self._run(task, {"resume": task_id}, started)

    def _record(self, tool: str, args: dict[str, object]) -> bool:
        """One audit row of the owner's own change or of a schedule's start, written first (like
        `folders`). No task id and no call number: it is not a tool call of any task."""
        assert self._settings is not None
        try:
            AuditLog(self._settings.data_dir / "ghost.db", self._settings.secret_values()).record(
                caller="ui", tool=tool, args_json=json.dumps(args), status="ok"
            )
        except (sqlite3.Error, OSError):
            log.warning("the audit log could not be written", exc_info=True)
            self.emit(NoticeMsg(text="The audit log is unavailable, so nothing was done."))
            return False
        return True

    def _delete_task(self, task_id: str) -> None:
        with self._lock:
            if self._store is None:
                return
            try:
                if not self._record("tasks.delete", {"id": task_id}):
                    return
                if not forget_tasks(self._store, [task_id]):
                    text = "Not deleted: the task is unknown, running now, or a file is in use."
                    self.emit(NoticeMsg(text=text))
                # A321 (as A175): a backup still there holds the old text, so say so
                data = self._store.data_dir
                if task_id in undo.tasks_with_backups(data) and not self._store.get(task_id):
                    text = (
                        "COULD NOT delete the kept old versions of files of this task. They "
                        f"still hold the old text in {data / 'undo'}. Close what has them open, "
                        f"then run: ghost forget {task_id}"
                    )
                    self.emit(NoticeMsg(text=printable(text)))
            except (sqlite3.Error, OSError):
                log.warning("a saved task could not be deleted", exc_info=True)
                self.emit(NoticeMsg(text="The task could not be deleted."))
            self._lists()

    def _leads(self) -> bool:
        """Only one `ghost ui` runs (and changes) the schedules: the one that holds the lock."""
        if self._settings is None:
            return False
        if self._leader is None:
            try:
                self._leader = try_lock_file(self._settings.data_dir / "locks" / "schedules.lock")
            except OSError:
                log.warning("the schedules lock could not be taken", exc_info=True)
        return self._leader is not None

    def _outside(self, task: str) -> str:
        """Why this request is not started (D70), or ""."""
        assert self._settings is not None
        roots = [str(root) for root, _ in folders.effective(self._settings)[0]]
        if outside := folders.named_outside(task, roots):
            return f"{printable(outside)} is not in one of your folders."
        return ""

    def _schedule(self, msg: ScheduleMessage) -> None:
        with self._lock:
            settings = self._settings
            if not self._leads():
                self.emit(NoticeMsg(text=_NOT_HERE))
                return
            assert settings is not None
            try:
                entries = schedules.load(settings.data_dir)
                self._adopt(entries)
                if isinstance(msg, ScheduleAdd):
                    if len(entries) >= schedules.MAX_SCHEDULES:
                        text = f"At most {schedules.MAX_SCHEDULES} schedules: delete one first."
                        raise schedules.ScheduleError(text)
                    if why := self._outside(msg.task):
                        raise schedules.ScheduleError(f"Not saved: {why}")
                    s = schedules.new(
                        msg.task, msg.kind, msg.time, msg.date, msg.weekday, self._clock()
                    )
                    args = {"id": s.id, "when": schedules.words(s), "task": s.task}
                    if not self._record("schedules.add", args):
                        return
                    schedules.save(settings.data_dir, [*entries, s])
                else:
                    s = next((e for e in entries if e.id == msg.id), None)
                    if s is None:
                        raise schedules.ScheduleError("There is no such schedule.")
                    if isinstance(msg, ScheduleRun):
                        if busy := self._busy():
                            raise schedules.ScheduleError(busy)
                        if self._still_waiting(s):
                            raise schedules.ScheduleError(_WAITS)
                        self._close_dialogs()
                        self._start_schedule(entries, s, None)
                    elif isinstance(msg, ScheduleDelete):
                        if not self._record("schedules.delete", {"id": s.id}):
                            return
                        schedules.save(settings.data_dir, [e for e in entries if e is not s])
                    elif isinstance(msg, ScheduleSet):
                        if not self._record(
                            "schedules.on" if msg.on else "schedules.off", {"id": s.id}
                        ):
                            return
                        if msg.on and not s.on:  # nothing due while it was off is run or missed
                            s.since, s.last = schedules.moment(self._clock()), ""
                        s.on, s.note = msg.on, ""
                        schedules.save(settings.data_dir, entries)
            except schedules.ScheduleError as e:
                self.emit(NoticeMsg(text=printable(str(e))))
            self._lists()

    def tick(self) -> None:
        """Called a few times a minute by the server: start what is due, note what was missed."""
        with self._lock:
            if self.closing or self._settings is None:
                return
            if self._leads():
                try:
                    self._run_due()
                except schedules.ScheduleError as e:
                    self._unsaved(e)
            self._lists()

    def _run_due(self) -> None:
        assert self._settings is not None
        entries, warning = schedules.read(self._settings.data_dir)
        if warning:
            return  # the page shows it
        self._adopt(entries)
        now = self._clock()
        pending = [(due, s) for s in entries if (due := schedules.due(s, now))]
        for (at, missed), s in sorted(pending, key=lambda p: p[0][0]):
            if missed or self._still_waiting(s):
                kind = "missed" if missed else "skipped"
                if not self._record(f"schedules.{kind}", {"id": s.id, "due": schedules.moment(at)}):
                    return
                s.last = at.date().isoformat()
                s.note = (
                    f"Missed the run of {schedules.moment(at)[:16]}: Ghost was closed, asleep or "
                    "busy for over an hour."
                    if missed
                    else f"Skipped the run of {schedules.moment(at)[:16]}. {_WAITS}"
                )
                schedules.save(self._settings.data_dir, entries)
            elif not self._busy():  # else it waits, for up to the hour
                self._start_schedule(entries, s, at)

    def _start_schedule(
        self, entries: list[schedules.Schedule], s: schedules.Schedule, at: datetime | None
    ) -> None:
        """Start one run (`at` None: Run now). What must not happen twice is saved first."""
        assert self._settings is not None
        why = self._outside(s.task)
        tool = "schedules.not_started" if why else "schedules.start"
        if not self._record(tool, {"id": s.id, "task": s.task}):
            return
        if at is not None:
            s.last = at.date().isoformat()
        s.note = ""
        status = "did not start" if why else "started"
        s.run = schedules.Run(at=schedules.moment(self._clock()), status=status, report=why)
        schedules.save(self._settings.data_dir, entries)  # if this fails, nothing is started
        if not why:
            kind = "scheduled" if at else "run_now"  # only Run now was a click (A325)
            started = StartedMsg(task_id="", text=printable(s.task), kind=kind, in_chat=False)
            self._run(s.task, {}, started, s.id)

    def _adopt(self, entries: list[schedules.Schedule]) -> None:
        """A316: a run Ghost was closed in the middle of never wrote its task's id down. It is
        looked for once: the same words, saved no earlier than the run started. From then on only
        the id counts. The run is "interrupted" either way."""
        lost = [
            s
            for s in entries
            if s.run and s.run.status == "started" and not s.run.task_id and s.id != self._of
        ]
        if not lost or self._store is None:
            return
        try:
            old = set(self._store.expired())
            rows = sorted(self._store.all(), key=lambda r: r.created)
            taken = {s.run.task_id for s in entries if s.run}
            for s in lost:
                assert s.run is not None
                # the list's times are UTC, the schedule's are local
                since = datetime.fromisoformat(s.run.at).astimezone(UTC)
                start = since.isoformat(timespec="seconds")
                s.run.task_id = next(
                    (
                        r.task_id
                        for r in rows
                        if r.task == s.task
                        and r.created >= start
                        and r.task_id not in old | taken
                        and not (r.state == "running" and self._store.is_running(r.task_id))
                    ),
                    "",
                )
                taken.add(s.run.task_id)
                s.run.status = "interrupted"
        except (sqlite3.Error, OSError):  # A327: also a lock file another program holds
            log.warning("the list of saved tasks could not be read", exc_info=True)
            return
        assert self._settings is not None
        schedules.save(self._settings.data_dir, entries)

    def _still_waiting(self, s: schedules.Schedule) -> bool:
        """Is the last run of `s` still saved, to be resumed?"""
        run = s.run
        if run is None or self._store is None:
            return False
        if not run.task_id:  # still "started": it could not be looked for, so do not pile up
            return run.status == "started" and s.id != self._of
        try:
            old = set(self._store.expired())
            return run.task_id not in old and self._store.get(run.task_id) is not None
        except sqlite3.Error:
            log.warning("the list of saved tasks could not be read", exc_info=True)
            return True  # not knowing, do not pile up

    def _unsaved(self, problem: schedules.ScheduleError) -> None:
        log.warning("%s", problem)
        self.emit(NoticeMsg(text=printable(str(problem))))

    def _keep_result(self, schedule: str, resumed: str, result: TaskResult | None) -> None:
        """Keep how a scheduled run (or the resume of one) ended with its schedule."""
        if self._settings is None or not self._leads():
            return
        if result is None and not schedule:
            return  # a resume that did not happen changes nothing
        try:
            entries = schedules.load(self._settings.data_dir)
            for s in entries:
                if s.run is None or not (s.id == schedule or s.run.task_id == resumed != ""):
                    continue
                if result is None:
                    s.run.status = "did not start"
                    s.run.report = "The console says why."
                else:  # what is kept on disk follows the history's rules (A317)
                    update: dict[str, object] = {
                        "actions": [_for_history(self._registry, a) for a in result.actions]
                    }
                    if result.private or may_hold_content(self._registry, result.actions):
                        update["summary"] = SUMMARY_NOT_KEPT
                    report = format_report(result.model_copy(update=update))
                    s.run.status = result.status
                    s.run.report = report.strip()[: schedules.REPORT_CHARS]
                    s.run.task_id = (result.task_id or "") if result.resumable else ""
                schedules.save(self._settings.data_dir, entries)
                return
        except schedules.ScheduleError as e:
            self._unsaved(e)  # A318: the owner must know the result was not kept

    def _waiting_tasks(self) -> list[WaitingTask]:
        store = self._store
        if store is None:
            return []
        old = set(store.expired())
        # `is_running` takes the lock for an instant: a `ghost resume` right then is told "busy"
        return [
            WaitingTask(
                id=r.task_id,
                task=shown(r.task or r.title, 300),
                updated=r.updated,
                reason=_short_reason(r.state, r.reason),
            )
            for r in store.all()
            if r.task_id not in old and not (r.state == "running" and store.is_running(r.task_id))
        ]

    def _lists(self, *, always: bool = False) -> None:
        """Send what waits and what is scheduled, if it changed (or `always`, to a new page)."""
        settings = self._settings
        if settings is None or self.page is None:
            return
        try:
            waiting = self._waiting_tasks()
        except (sqlite3.Error, OSError):
            log.warning("the list of saved tasks could not be read", exc_info=True)
            waiting = []
        entries, warning = schedules.read(settings.data_dir)
        if not warning and self._leads():
            try:
                self._adopt(entries)
            except schedules.ScheduleError as e:
                self._unsaved(e)
        now = self._clock()
        ids = {w.id for w in waiting}
        infos = []
        for s in entries:
            at = schedules.next_run(s, now)
            run = s.run and RunInfo(
                at=s.run.at,
                status=printable(s.run.status),
                report="\n".join(printable(line) for line in s.run.report.split("\n")),
                waiting=s.run.task_id in ids,
            )
            infos.append(
                ScheduleInfo(
                    id=s.id,
                    task=printable(s.task),
                    when=schedules.words(s),
                    on=s.on,
                    next=schedules.moment(at)[:16] if at else "",
                    note=printable(s.note),
                    run=run,
                )
            )
        problem = warning or ("" if self._leads() else _NOT_HERE)
        msg = ListsMsg(waiting=waiting, schedules=infos, problem=printable(problem))
        dumped = msg.model_dump_json()
        if always or dumped != self._lists_sent:
            self._lists_sent = dumped
            self.emit(msg)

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
        self.closing = True
        if signing := self._signin:
            signing[1].cancel()
        self.stop()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(wait)
        with self._lock:
            if self._leader is not None:
                self._leader.close()
                self._leader = None

    def close(self) -> None:
        """Ctrl+C: from a signal handler, so no lock is taken here."""
        self.closing = True
        self.stop()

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


def _short_reason(state: str, reason: str) -> str:
    """Why a saved task stopped, for a list: the task's own report has the whole message."""
    if state == "running":
        return "stopped without a message"
    if "HTTP 429" in reason:
        return "the request limit of the AI provider was reached"
    return shown(reason or "stopped", 200)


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
