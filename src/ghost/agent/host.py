"""The trusted side of the agent loop: the executor, the model, the owner and the record (D57-D58).

`LocalHost` answers the loop's questions in the same process, which is what Ghost did before
Phase 8b (Linux, `GHOST_SANDBOX=false`, and almost every test). `BoxHost` serves a loop that runs
in the box: a process that can reach nothing of the owner's and holds no key. It reads the box's
requests as JSON lines, checks every one, and answers from its own state. **The host never trusts
the box**:

- every request is a Pydantic model that forbids unknown fields, inside a size cap; a bad line, an
  unknown request or a broken pipe ends the box and the task without acting;
- every request is bound to the one task the host started: the task id, the audit rows and the
  call numbers are the host's, never the box's;
- a held call has a name only the host knows, is asked at most once and committed at most once;
  the executor decides again at commit, as it always did (D33);
- the limits that protect the owner (model calls, tokens, time, the number of calls and prompts,
  the denial limit) are counted here, from the host's own records (D58);
- the report, the `task.end` row and the history entry are built from the audit log and from the
  host's own counts. The box adds only the words of its claim (the model's summary, the reason),
  which are shown as the model's claim and escaped.

This module imports neither LangGraph nor anything of the box.
"""

from __future__ import annotations

import contextlib
import json
import logging
import queue
import sys
import threading
import time
import unicodedata
from collections.abc import Callable, Sequence
from typing import IO, Any, Protocol, TextIO

from pydantic import TypeAdapter, ValidationError

from ghost.agent.ending import NO_TEXT, audit_end, quietly, remember
from ghost.agent.errors import CannotResume, HostError
from ghost.agent.messages import build_tools, estimate_tokens, prompt_name
from ghost.agent.record import (
    LIMITS,
    TASK_END,
    UNANSWERED,
    ActionRecord,
    Limits,
    TaskResult,
    audit_kind,
    shown,
    shown_args,
    stop,
)
from ghost.agent.store import TaskStore, lock_task, new_task_id, valid_id
from ghost.agent.wire import (
    MAX_LINE,
    Answer,
    Ask,
    AuditCall,
    AuditRow,
    Begin,
    CancelMsg,
    Cannot,
    Chat,
    Claim,
    Commit,
    CommitResult,
    Counters,
    ErrorInfo,
    Facts,
    Finish,
    Hello,
    LimitsMsg,
    PrepareResult,
    Request,
    Say,
    Skipped,
)
from ghost.agent.wire import Prepare as PrepareReq
from ghost.executor import Executor
from ghost.llm import ChatModel, LLMError, Reply
from ghost.log import scrub
from ghost.memory import Preference
from ghost.security.approval import printable
from ghost.storage import AuditLog
from ghost.tools.base import ToolRegistry

log = logging.getLogger("ghost.agent")

# --- what the host holds the box to ---------------------------------------------------------------

BOX_SILENCE_S = 180.0  # a box that sends nothing for this long (and is not being answered) is stuck
CANCEL_GRACE_S = 10.0  # after Stop, how long the box has to end by itself
MAX_CALLS = 200  # prepared calls (and so prompts) in one task: a flood is not a task
MAX_SAYS = 5000  # lines the box may put on the owner's screen in one task
MAX_SKIPPED = 50  # "not run" entries it may add to the report
MAX_REQUESTS = 20 * MAX_CALLS  # requests of any kind in one task: a stream of them is not a task
OVERTIME_S = 60.0  # how far past the time limit the box may still be talking before it is ended
_SKIP_TOOL_CHARS = 100
_SKIP_ARG_CHARS = 160
_INTERRUPTED = "it may have run partly or fully: check what it was acting on"
_SLICE = 0.1
_REQUEST = TypeAdapter(Request)
_SAID_CHARS = 2000


class BoxProcess(Protocol):
    """What the host needs of the box: `subprocess.Popen` and `platform.BoxProcess` both fit."""

    stdin: IO[bytes]
    stdout: IO[bytes]
    stderr: IO[bytes]

    def poll(self) -> int | None: ...

    def kill(self) -> None: ...

    def wait(self, timeout: float | None = None) -> int: ...


# --- the facts both hosts give --------------------------------------------------------------------


def _preferences(executor: Executor, notes: list[str]) -> list[Preference]:
    """The owner's standing preferences as they are now (also on a resume). Memory off, or a file
    that cannot be read: none, and the owner is told."""
    memory = executor.memory
    if memory is None:
        return []
    try:
        prefs, damaged = memory.preferences()
    except Exception:  # sqlite3.Error; anything else is a bug that must not stop the task
        log.exception("memory.db could not be read")
        notes.append("Memory could not be read: this task starts without your preferences.")
        return []
    if damaged:
        notes.append(f"{damaged} damaged row(s) in memory.db were skipped (ghost memory shows it).")
    return prefs


def build_facts(executor: Executor, registry: ToolRegistry) -> Facts:
    offered = [t for n in sorted(executor.agent_tools) if (t := registry.get(n)) is not None]
    tools, by_model = build_tools(offered)
    notes: list[str] = []
    return Facts(
        roots=[str(r) for r in executor.roots],
        desktop_apps=sorted(executor.desktop_apps),
        browser=executor.web.enabled,
        vision_tools="desktop.describe" in executor.agent_tools,
        memory_tools="memory.remember" in executor.agent_tools,
        web_search="web.search" in executor.agent_tools,
        services=sorted(prompt_name(c.service) for c in executor.mcp.all())
        if "mcp.call" in executor.agent_tools
        else [],
        preferences=_preferences(executor, notes),
        tools=tools,
        by_model=by_model,
        risks={t.name: int(t.risk) for t in registry.all()},
        notes=notes,
        vision_calls=executor.vision_calls,
        vision_tokens=executor.vision_tokens,
        private_read=executor.web.private_read,
    )


def _start_task(executor: Executor, task_id: str, resumed: bool, private: bool) -> None:
    """A task's state in the executor: no approvals and a clear mark, except what was inherited
    from an earlier task of its chat (D68) and, on a resume, what this task itself read and how
    many searches it sent (from the audit log)."""
    executor.end_task()
    executor.web.private_read = private
    if resumed:
        executor.web.private_read = private or executor.audit.read_private(task_id)
        executor.web.searches = executor.audit.searches_sent(task_id)


def _counters(executor: Executor) -> Counters:
    return Counters(
        private_read=executor.web.private_read,
        vision_calls=executor.vision_calls,
        vision_tokens=executor.vision_tokens,
    )


# --- in this process ------------------------------------------------------------------------------


class LocalHost:
    """The loop and the executor in one process. Every method is what the loop did itself before the
    host existed; nothing about the order or the numbers has changed."""

    def __init__(
        self,
        executor: Executor,
        registry: ToolRegistry,
        llm: ChatModel,
        task_id: str,
        out: TextIO,
        *,
        private: bool = False,
        follow_up: bool = False,
    ) -> None:
        self.executor, self.registry, self.llm = executor, registry, llm
        self.task_id, self.out = task_id, out
        self.inherited, self.follow_up = private, follow_up
        executor.announce = self.say
        self._private = private  # the mark as it stood when the task ended

    @property
    def cancelled(self) -> bool:
        return self.executor.cancel.cancelled

    @property
    def private_read(self) -> bool:
        return self.executor.web.private_read

    @property
    def vision(self) -> tuple[int, int]:
        return self.executor.vision_calls, self.executor.vision_tokens

    def last_call_number(self) -> int:
        return self.executor.audit.last_call_number(self.task_id)

    def begin(self, *, resumed: bool, private_read: bool) -> Facts:
        # nothing is remembered, except what the task itself says it read
        inherited = self.inherited or (resumed and private_read)
        _start_task(self.executor, self.task_id, resumed, inherited)
        return build_facts(self.executor, self.registry)

    def chat(self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]) -> Reply:
        return self.llm.chat(messages, tools)

    def prepare(self, name: str, raw: str, n: int) -> PrepareResult:
        prepared = self.executor.prepare(
            name, raw, caller="agent", task_id=self.task_id, call_id=str(n)
        )
        counters = _counters(self.executor)
        if prepared.final is not None:  # denied or invalid: already audited
            return PrepareResult(final=prepared.final, counters=counters)
        token = self.executor.hold(prepared)
        return PrepareResult(token=token, asks=prepared.request is not None, counters=counters)

    def holds(self, token: object) -> bool:
        return self.executor.holds(token)

    def needs_answer(self, token: object) -> bool:
        prepared = self.executor.peek(token)
        return prepared is not None and prepared.request is not None

    def ask(self, token: str) -> None:
        prepared = self.executor.peek(token)
        if prepared is None or prepared.request is None:
            return
        try:
            self.executor.ask(prepared)
        except BaseException:
            self.executor.abandon(prepared)  # Ctrl+C at the prompt
            raise

    def commit(self, token: str) -> CommitResult | None:
        prepared = self.executor.take(token)  # once; None for a stale or forged token
        if prepared is None:
            return None
        obs = self.executor.commit(prepared)
        operations = prepared.request.operations if prepared.request is not None else None
        return CommitResult(
            obs=obs,
            operations=operations,
            ran=prepared.ran,
            counters=_counters(self.executor),
        )

    def audit_call(self, n: int) -> dict[str, Any] | None:
        return self.executor.audit.find_call(self.task_id, str(n))

    def skipped(self, n: int, tool: str, args: str, why: str) -> None:
        """The loop's own record has it; there is nothing to add."""

    def say(self, line: str) -> None:
        print(line, file=self.out, flush=True)

    def end_task(self) -> None:
        self._private = self.inherited or self.executor.web.private_read
        self.executor.end_task()

    def finish(self, result: TaskResult, *, task: str, resumed: bool) -> TaskResult:
        summary = _plain_spaces(result.summary)
        result = result.model_copy(update={"private": self._private, "summary": summary})
        quietly(audit_end, self.executor.audit, self.task_id, result)
        # `seen`: Ghost's own rows, as for a box: the saved state is not trusted for this (A163)
        seen = every_row(self.executor.audit, self.task_id)
        return remember(
            self.executor.memory, self.registry, self.task_id, task, resumed, result, seen=seen,
            follow_up=self.follow_up,
        )  # fmt: skip


def _plain_spaces(text: str) -> str:
    """For the model's summary only (A227): models write U+202F between a number and its unit,
    and `printable` would show it as a code. Prompts, paths and arguments keep the codes."""
    return "".join(" " if unicodedata.category(c) == "Zs" else c for c in text)


# --- the box's host -------------------------------------------------------------------------------


def _denied_without_answer(reason: str) -> bool:
    """The approver reports an absent owner (a timeout, no console, Stop) as a deny: it is not a
    "no" and must not count as one."""
    return any(m in reason for m in UNANSWERED)


def _not_approved(row: dict[str, Any]) -> bool:
    """The question got no yes (a no, or nobody answered). `approved` is 0 also where Ghost itself
    refused after a yes (the files changed meanwhile): that is not the owner's (A275)."""
    return row["approved"] == 0 and (row["error"] or "").startswith("not approved: ")


def _action_from_row(row: dict[str, Any]) -> ActionRecord | None:
    """One call as the audit log says it went: Ghost's own account, in the form the report uses."""
    call_id = row.get("call_id")
    if not isinstance(call_id, str) or not call_id.isdecimal():
        return None
    status, error = str(row["status"]), row["error"] or ""
    denied_by: str | None = None
    if status == "started":  # written before acting and never finished
        status, error = "interrupted", _INTERRUPTED
    elif status == "denied":
        if _not_approved(row):
            reason = error.removeprefix("not approved: ")
            if "cancelled" in reason or "interrupted" in reason:  # Stop cut the question off
                status, denied_by, error = "cancelled", None, "not answered"
            elif _denied_without_answer(reason):
                denied_by = "timeout"
            else:
                denied_by = "user"
        else:
            denied_by = "policy"
    verified = row["verified"]
    return ActionRecord(
        n=int(call_id),
        tool=str(row["tool"])[:100],
        args=shown_args(str(row["tool"]), row["args_json"] or ""),
        status=status,
        denied_by=denied_by,
        verified=None if verified is None else bool(verified),
        audit_id=row["id"],
        error=shown(error, 300) if error else None,
    )


class _Gone(Exception):
    """The box ended, was ended, or broke the protocol: `args[0]` says how, for the report."""


def every_row(audit: AuditLog, task_id: str) -> list[ActionRecord]:
    """One record per audit row of the task (not per call number): what the summary rule reads."""
    rows = audit.task_rows(task_id)
    return [r for row in rows if row["tool"] != TASK_END and (r := _action_from_row(row))]


class BoxHost:
    """Serves one task to one box. Build it, call `serve(process, hello)`."""

    def __init__(
        self,
        executor: Executor,
        registry: ToolRegistry,
        llm: ChatModel,
        task_id: str,
        out: TextIO,
        limits: Limits,
        clock: Callable[[], float],
        store: TaskStore | None,
        *,
        silence: float = BOX_SILENCE_S,
        grace: float = CANCEL_GRACE_S,
        private: bool = False,
        follow_up: bool = False,
    ) -> None:
        self.inherited, self.follow_up = private, follow_up  # the host's own record (D68)
        self.private = private  # the mark as it stood when the box ended
        self.executor, self.registry, self.llm = executor, registry, llm
        self.task_id, self.out, self.limits, self.clock = task_id, out, limits, clock
        self.store = store
        self._silence, self._grace = silence, grace
        # the host's own count of what the task has used (a resume starts from what was recorded)
        self.model_calls = self.tokens = self.prompt_tokens = self.completion_tokens = 0
        self.est_tokens = self.vision_calls = self.vision_tokens = 0
        self.seconds_before = 0.0
        self._vision_base = (0, 0)
        self.denials = 0
        self.prepared = 0
        self.said = 0
        # the host's own line, not the box's `say`: it cannot be faked away or used up (A189)
        executor.announce = lambda line: print(line, file=self.out, flush=True)
        self.started = clock()
        self.waited = 0.0
        self._begun = False
        self._tools: list[dict[str, Any]] = []
        self._held: str | None = None
        self._mode = ""  # the Hello's: the host's own word for new or resume
        self._top = 0  # the highest call number this box has prepared or skipped
        self._base = 0  # the newest call number the audit log knew when this box started
        self._requests = 0
        self._chat_dead = False  # a model request failed: the loop ends the task, so no more
        self.failed_requests = 0
        self._operations: dict[int, int] = {}
        self._skipped: dict[int, ActionRecord] = {}
        self._claim: Claim | None = None
        self._refusal: str | None = None  # a resume the box cannot do: why
        self._proc: BoxProcess | None = None
        self._wlock = threading.Lock()
        self._inbox: queue.Queue[tuple[str, bytes]] = queue.Queue()
        self._done = threading.Event()
        self._cancel_sent_at: float | None = None
        self.resumed = False
        self.refusal_deletes = False

    # -- what was used before this process: the `task.end` rows of the task ----------------------

    def _load_prior(self, rows: list[dict[str, Any]]) -> None:
        """A resumed task starts from the totals its last `task.end` row recorded, which are the
        host's own numbers (the box cannot write the audit log)."""
        ends = [r for r in rows if r["tool"] == TASK_END]
        if not ends:
            return
        try:
            usage = json.loads(ends[-1]["args_json"] or "{}")
            self.model_calls = int(usage.get("model_calls", 0))
            self.prompt_tokens = int(usage.get("tokens_in", 0))
            self.completion_tokens = int(usage.get("tokens_out", 0))
            self.tokens = self.prompt_tokens + self.completion_tokens
            self.est_tokens = int(usage.get("estimated_tokens", 0))
            self.vision_calls = int(usage.get("vision_calls", 0))
            self.vision_tokens = int(usage.get("vision_tokens", 0))
            self.seconds_before = float((ends[-1]["duration_ms"] or 0) / 1000)
        except (ValueError, TypeError, AttributeError):  # our own row, but be strict anyway
            log.warning("the last task.end row of this task could not be read")
        self.denials = sum(
            1
            for r in rows
            if r["tool"] != TASK_END
            and r["status"] == "denied"
            and _not_approved(r)
            and not _denied_without_answer((r["error"] or "").removeprefix("not approved: "))
        )

    # -- the pipe ---------------------------------------------------------------------------------

    def _send(self, obj: dict[str, Any]) -> None:
        line = json.dumps(obj, ensure_ascii=True, separators=(",", ":")) + "\n"
        data = line.encode("ascii")
        if len(data) > MAX_LINE:
            raise HostError("too_large", "an answer was larger than the line cap")
        assert self._proc is not None
        with self._wlock:
            try:
                self._proc.stdin.write(data)
                self._proc.stdin.flush()
            except (OSError, ValueError) as e:  # the box is gone (a broken or closed pipe)
                raise _Gone("the pipe to the box broke") from e

    def _answer(self, req_id: int, result: dict[str, Any] | None = None, error=None) -> None:
        answer = Answer(id=req_id, ok=error is None, result=result, error=error)
        try:
            self._send(answer.model_dump(mode="json"))
        except HostError as e:  # too large: say so instead
            failed = Answer(id=req_id, ok=False, error=ErrorInfo(kind=e.kind, message=str(e)))
            self._send(failed.model_dump(mode="json"))

    def _read_stdout(self, stream: IO[bytes]) -> None:
        """One thread: lines from the box into the inbox, at most `MAX_LINE` bytes each."""
        try:
            while True:
                raw = stream.readline(MAX_LINE + 2)
                if not raw:
                    break
                if len(raw) > MAX_LINE + 1 or (len(raw) > MAX_LINE and not raw.endswith(b"\n")):
                    self._inbox.put(("toolong", b""))
                    return
                self._inbox.put(("line", raw))
        except (OSError, ValueError):
            pass
        self._inbox.put(("eof", b""))

    @staticmethod
    def _read_stderr(stream: IO[bytes]) -> None:
        """One thread: what the box writes to stderr is data. It is logged (as an escaped JSON
        value, by the log formatter) and never printed raw; the pipe is always drained."""
        count = 0
        try:
            for raw in iter(lambda: stream.readline(8192), b""):
                count += 1
                if count <= 200:
                    text = raw.decode("utf-8", "replace").rstrip("\r\n")
                    log.info("box stderr", extra={"box_stderr": scrub(text)[:2000]})
        except (OSError, ValueError):
            pass

    def _next_request(self) -> Request:
        try:
            kind, raw = self._inbox.get(timeout=self._silence)
        except queue.Empty:
            raise _Gone(f"the box sent nothing for {self._silence:.0f}s") from None
        if kind == "eof":
            raise _Gone("the box closed the pipe")
        if kind == "toolong":
            raise _Gone("the box sent a line over the size cap")
        try:
            return _REQUEST.validate_python(json.loads(raw))
        except (ValueError, RecursionError, ValidationError) as e:
            # the model never says what was wrong with a line: only the type, never the text
            raise _Gone(
                f"the box sent a line that is not a valid request ({type(e).__name__})"
            ) from None

    def _watch_cancel(self) -> None:
        """Stop: tell the box once, and end it if it has not ended after the grace period."""
        cancel = self.executor.cancel
        while not self._done.wait(0.05):
            if cancel.cancelled and self._cancel_sent_at is None:
                self._cancel_sent_at = time.monotonic()
                try:
                    self._send(CancelMsg(cancel=True).model_dump())
                except (_Gone, HostError):
                    return
            if (
                self._cancel_sent_at is not None
                and time.monotonic() - self._cancel_sent_at > self._grace
            ):
                log.warning("the box did not end after Stop: it is ended")
                if self._proc is not None:
                    self._proc.kill()
                return

    # -- the loop: one request at a time ----------------------------------------------------------

    def serve(self, process: BoxProcess, hello: Hello) -> str | None:
        """Send the first line, then answer requests until the box finishes or breaks. Returns None
        if it finished (`self._claim` is set), or the reason it did not. Never raises for the box's
        sake; Ctrl+C in this thread ends the box and propagates."""
        self._proc = process
        self._mode, self._base = hello.mode, hello.last_call_number
        threads = [
            threading.Thread(target=self._read_stdout, args=(process.stdout,), daemon=True),
            threading.Thread(target=self._read_stderr, args=(process.stderr,), daemon=True),
            threading.Thread(target=self._watch_cancel, daemon=True, name="ghost-box-cancel"),
        ]
        for t in threads:
            t.start()
        reason: str | None = None
        try:
            self._send(hello.model_dump(mode="json"))
            while True:
                req = self._next_request()
                self._requests += 1
                if self._requests > MAX_REQUESTS:
                    raise _Gone("the box sent more requests than a task needs")
                if self._elapsed() > self.limits.seconds + OVERTIME_S:
                    raise _Gone("the time limit is long past")
                self._handle(req)
                if isinstance(req, Finish | Cannot):
                    break
        except _Gone as e:
            reason = str(e)
        except HostError as e:
            reason = f"the box asked for something the host refuses ({e.kind}: {e})"
        finally:
            self._done.set()
            self._stop_box(process)
            for t in threads[:2]:
                t.join(2)
            quietly(self._drop_held)  # a call still held gets its row, as if Stop had cut it off
        return reason

    @staticmethod
    def _stop_box(process: BoxProcess) -> None:
        """The box has what it needs or it is ending: close its input, give it a moment, end it."""
        with contextlib.suppress(OSError, ValueError):
            process.stdin.close()
        with contextlib.suppress(Exception):  # still running, or already gone
            process.wait(3)
        if process.poll() is None:
            process.kill()
            try:
                process.wait(5)
            except Exception:
                log.warning("the box could not be waited for")

    def _handle(self, req: Request) -> None:
        try:
            result = self._dispatch(req)
        except _Gone:
            raise
        except LLMError as e:
            self._answer(req.id, error=ErrorInfo(kind=f"llm:{e.kind}", message=str(e)[:500]))
            return
        except HostError as e:
            if e.kind == "too_large":
                raise
            self._answer(req.id, error=ErrorInfo(kind=e.kind, message=str(e)[:500]))
            return
        self._answer(req.id, result=result)

    def _dispatch(self, req: Request) -> dict[str, Any]:
        if isinstance(req, Begin):
            return self._begin(req)
        if isinstance(req, Cannot):
            return self._cannot(req)
        if not self._begun:
            raise HostError("refused", "the first request must be `begin`")
        if isinstance(req, Chat):
            return self._chat(req)
        if isinstance(req, PrepareReq):
            return self._prepare(req)
        if isinstance(req, Ask):
            return self._ask(req)
        if isinstance(req, Commit):
            return self._commit(req)
        if isinstance(req, AuditCall):
            return self._audit_call(req)
        if isinstance(req, Say):
            return self._say(req)
        if isinstance(req, Skipped):
            return self._note_skipped(req)
        assert isinstance(req, Finish)
        self._claim = req.claim
        return {}

    # -- the requests -----------------------------------------------------------------------------

    def _begin(self, req: Begin) -> dict[str, Any]:
        if self._begun:
            raise HostError("refused", "`begin` was already sent")
        if req.resumed != (self._mode == "resume"):  # the host knows which it started (A161)
            raise HostError("refused", "`begin` does not say what the host's first line said")
        self._begun = True
        self.resumed = self._mode == "resume"
        # the box's flag can only make the host stricter; the inherited mark is the host's own
        inherited = self.inherited or (self.resumed and req.private_read)
        _start_task(self.executor, self.task_id, self.resumed, inherited)
        if self.resumed and self.store is not None:
            quietly(self.store.set_state, self.task_id, "running")
        facts = build_facts(self.executor, self.registry)
        self._tools = facts.tools
        self._vision_base = (self.executor.vision_calls, self.executor.vision_tokens)
        return facts.model_dump(mode="json")

    def _cannot(self, req: Cannot) -> dict[str, Any]:
        """The loop found that a resume cannot go on. That can only be the first thing it says, in
        a resume; anywhere else it is a way out of the record, and the box is ended (A148)."""
        if self._mode != "resume" or self._begun:
            raise _Gone("the box said it cannot resume, outside the first moment of a resume")
        self._refusal = printable(scrub(req.reason))[:1000]
        self.refusal_deletes = req.delete
        return {}

    def _elapsed(self) -> float:
        return self.seconds_before + self.clock() - self.started - self.waited

    def _chat(self, req: Chat) -> dict[str, Any]:
        lim = self.limits
        if self.executor.cancel.cancelled:  # Stop was pressed: nothing more goes to the provider
            raise HostError("cancelled", "cancelled")
        if self._chat_dead:  # the loop ends the task at the first failed request (A149)
            raise HostError("refused", "a model request failed: there are no more")
        if self.model_calls + self.failed_requests >= lim.model_calls:
            raise HostError("limit", f"the limit of {lim.model_calls} model calls is reached")
        if self._elapsed() > lim.seconds:
            raise HostError("limit", f"the time limit ({lim.seconds:.0f}s) is reached")
        if self.tokens + self.est_tokens >= lim.tokens:
            raise HostError("limit", f"the limit of {lim.tokens} tokens is reached")
        # the host's own tool list goes to the model, whatever the box says it offers
        messages = [m.model_dump(mode="json", exclude_unset=True) for m in req.messages]
        if estimate_tokens(messages, self._tools) > lim.input_tokens:
            raise HostError("limit", "the request is larger than one request may be")
        cancel = self.executor.cancel
        box: list[tuple[bool, Any]] = []
        done = threading.Event()

        def work() -> None:
            try:
                box.append((True, self.llm.chat(messages, self._tools)))
            except BaseException as e:  # handed to the waiting thread
                box.append((False, e))
            finally:
                done.set()

        threading.Thread(target=work, daemon=True, name="ghost-model-request").start()
        while not done.wait(_SLICE):
            if cancel.cancelled:  # Stop does not wait for a slow answer (it is dropped on arrival)
                self.model_calls += 1  # sent, and may be billed: an estimate
                self.est_tokens += estimate_tokens(messages, self._tools)
                raise HostError("cancelled", "cancelled")
        ok, value = box[0]
        if not ok:
            if isinstance(value, LLMError):
                if value.kind == "tool_rejected":  # sent, refused, may be billed (A36)
                    self.model_calls += 1
                    self.est_tokens += estimate_tokens(messages, self._tools)
                else:  # any other failure ends the in-process loop: here it ends the requests
                    self._chat_dead = True
                    self.failed_requests += 1
                raise value
            self._chat_dead = True
            self.failed_requests += 1
            log.error("the model request failed", exc_info=value)
            raise HostError("internal", f"the model request failed ({type(value).__name__})")
        reply: Reply = value
        self.model_calls += 1
        if reply.refused:  # no usage came back (A36)
            self.est_tokens += estimate_tokens(messages, self._tools)
        self.tokens += reply.usage.total_tokens
        self.prompt_tokens += reply.usage.prompt_tokens
        self.completion_tokens += reply.usage.completion_tokens
        return reply.model_dump(mode="json")

    def _prepare(self, req: PrepareReq) -> dict[str, Any]:
        if self.prepared >= MAX_CALLS:
            raise HostError("limit", f"a task may prepare at most {MAX_CALLS} calls")
        if self._elapsed() > self.limits.seconds + 60:
            raise HostError("limit", "the time limit is long past")
        self._number(req.n, req.name)
        self._drop_held()  # one call at a time: the one still held ends here, with its row
        self.prepared += 1
        prepared = self.executor.prepare(
            req.name, req.raw, caller="agent", task_id=self.task_id, call_id=str(req.n)
        )
        counters = _counters(self.executor)
        if prepared.final is not None:  # denied or invalid: already audited
            return PrepareResult(final=prepared.final, counters=counters).model_dump(mode="json")
        self._held = self.executor.hold(prepared)
        asks = prepared.request is not None
        return PrepareResult(token=self._held, asks=asks, counters=counters).model_dump(mode="json")

    def _number(self, n: int, name: str) -> None:
        """The host owns the call numbers (A146). The loop counts up; a number is never used twice
        in this box, and a number the audit log already has a row for is used again only if that
        row says the call never began (`audit_kind`: after a stop, a resume asks afresh). Gaps are
        harmless (the loop's "not run" entries take numbers too), so only order is checked. A re-run
        is the same call: the row's tool must be the one now prepared (A162), or the report, which
        keeps the newest row of a number, would hide the first call."""
        if n <= self._top:
            raise HostError("refused", f"call number {n} is not above the last one ({self._top})")
        if n <= self._base:
            row = self.executor.audit.find_call(self.task_id, str(n))
            if audit_kind(row) != "again":
                raise HostError("refused", f"call {n} has already run or been answered")
            if row is not None and row["tool"] != name:
                raise HostError("refused", f"call {n} was another tool before: {row['tool']}")
        self._top = n

    def _drop_held(self) -> None:
        """A call that is held and will not be committed (the box prepared another, Ctrl+C at the
        prompt, the box ended) gets its audit row now: the owner's "no" if there was one, else a
        cancelled row. The call never runs."""
        token, self._held = self._held, None
        if token is None:
            return
        prepared = self.executor.take(token)
        if prepared is None or prepared.final is not None:
            return
        answer = prepared.answer
        if answer is not None and not answer.approved and prepared.ask_error is None:
            self.executor.commit(prepared)  # a denied call cannot run: this records the "no"
        else:
            self.executor.abandon(prepared)

    def _ask(self, req: Ask) -> dict[str, Any]:
        prepared = self.executor.peek(req.token)
        if prepared is None or prepared.request is None:
            raise HostError("refused", "no held call here needs an answer")
        if prepared.answer is not None or prepared.ask_error is not None:
            raise HostError("refused", "this call was already asked")
        if self.denials >= self.limits.user_denials:
            raise HostError("limit", f"the owner denied {self.denials} actions: no more questions")
        start = self.clock()
        try:
            self.executor.ask(prepared)
        except BaseException:
            self._drop_held()  # Ctrl+C at the prompt: the call gets its row
            raise
        finally:
            self.waited += self.clock() - start
        answer = prepared.answer
        if (
            answer is not None
            and not answer.approved
            and not answer.unattended
            and not self.executor.cancel.cancelled
            and not _denied_without_answer(answer.reason or "")
        ):
            self.denials += 1  # a real "no": counted here, not by the box (A25)
        return {"counters": _counters(self.executor).model_dump()}

    def _commit(self, req: Commit) -> dict[str, Any]:
        prepared = self.executor.take(req.token)  # once; None for a stale or forged token
        if prepared is None:  # a forged or used token takes nothing: what is held stays held
            return {"done": None}
        self._held = None
        obs = self.executor.commit(prepared)
        operations = prepared.request.operations if prepared.request is not None else None
        if operations is not None and (call_id := prepared.call.call_id) and call_id.isdecimal():
            self._operations[int(call_id)] = operations
        done = CommitResult(
            obs=obs, operations=operations, ran=prepared.ran, counters=_counters(self.executor)
        )
        return {"done": done.model_dump(mode="json")}

    def _audit_call(self, req: AuditCall) -> dict[str, Any]:
        row = self.executor.audit.find_call(self.task_id, str(req.n))  # this task's, only
        if row is None:
            return {"row": None}
        keep = AuditRow.model_validate({k: row[k] for k in AuditRow.model_fields})
        return {"row": keep.model_dump(mode="json")}

    def _say(self, req: Say) -> dict[str, Any]:
        if self.said < MAX_SAYS:
            self.said += 1
            print(printable(scrub(req.line))[:_SAID_CHARS], file=self.out, flush=True)
        return {}

    def _note_skipped(self, req: Skipped) -> dict[str, Any]:
        """An entry for the report: the loop's own reason (the wire allows nothing else), a tool
        name only if it is a registered one, a short escaped copy of the arguments (A154)."""
        self._number(req.n, req.tool)
        if len(self._skipped) < MAX_SKIPPED:
            known = self.registry.get(req.tool) is not None
            self._skipped[req.n] = ActionRecord(
                n=req.n,
                tool=req.tool[:_SKIP_TOOL_CHARS] if known else "<unknown>",
                args=shown(req.args[:_SKIP_ARG_CHARS]),
                status="skipped",
                error=req.why,
            )
        return {}

    # -- the end: built from the host's own records ----------------------------------------------

    def actions(self) -> list[ActionRecord]:
        """Ghost's account of the task's calls, from the audit log (the newest row of each call
        number) with the host's own notes: what was asked how many operations, a call that was held
        and never ran, and the loop's "not run" entries for numbers that have no row."""
        by_n: dict[int, ActionRecord] = {}
        for row in self.executor.audit.task_rows(self.task_id):
            if row["tool"] != TASK_END and (record := _action_from_row(row)) is not None:
                by_n[record.n] = record
        for n, record in self._skipped.items():
            by_n.setdefault(n, record)
        for n, count in self._operations.items():
            if n in by_n:
                by_n[n].operations = count
        return [by_n[n] for n in sorted(by_n)]

    def every_row(self) -> list[ActionRecord]:
        """One record per audit row of the task, not one per call number: what the summary rule
        (`may_hold_content`) looks at, so a number used twice hides nothing (A146)."""
        return every_row(self.executor.audit, self.task_id)

    def result(self, reason: str | None) -> TaskResult:
        """The task's result. `reason` is why the box did not finish (None if it did)."""
        actions = self.actions()
        claim = self._claim
        if claim is None:
            base = stop("unfinished", f"the box ended without a result ({reason})", resumable=True)
        else:
            base = TaskResult(
                status=claim.status,
                summary=_plain_spaces(claim.summary),
                reason=claim.reason,
                evidence=claim.evidence,
                answer_only=claim.status == "done" and not claim.evidence,
                resumable=claim.resumable,
            )
            if claim.status == "done" and claim.evidence:
                problems = self._evidence_problems(claim.evidence, actions)
                if problems:  # the audit log does not back what the box says
                    base = stop("unfinished", f"the claim of success was not backed: {problems}")
        if base.resumable and not self._can_resume():
            base = base.model_copy(update={"resumable": False})
        calls, tokens = self.executor.vision_calls, self.executor.vision_tokens
        return base.model_copy(
            update={
                "private": self.private,
                "actions": actions,
                "model_calls": self.model_calls,
                "tokens": self.tokens,
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
                "estimated_tokens": self.est_tokens,
                "vision_calls": self.vision_calls + calls - self._vision_base[0],
                "vision_tokens": self.vision_tokens + tokens - self._vision_base[1],
                "seconds": round(self._elapsed(), 1),
                "task_id": self.task_id if self.store else None,
            }
        )

    @staticmethod
    def _evidence_problems(evidence: list[int], actions: list[ActionRecord]) -> str:
        by_audit = {a.audit_id: a for a in actions if a.audit_id is not None}
        problems = []
        for audit_id in dict.fromkeys(evidence):
            record = by_audit.get(audit_id)
            if record is None or record.status != "ok" or record.verified is False:
                problems.append(f"audit id {audit_id}")
        return ", ".join(problems)

    def _can_resume(self) -> bool:
        """A task can be continued only if a saved task is there to continue."""
        if self.store is None:
            return False
        return self.store.has_checkpoint(self.task_id)  # the box's file: opened defensively


# --- starting a task in a box ---------------------------------------------------------------------

Spawn = Callable[[str], BoxProcess]  # task id -> the box for that one task (its folder, its SID)


def _hello(
    host: BoxHost,
    store: TaskStore | None,
    *,
    mode: str,
    task: str,
    title: str,
    llm_url: str,
    llm_model: str,
    last_call: int,
    earlier: str = "",
) -> Hello:
    lim = host.limits
    return Hello(
        task_id=host.task_id,
        mode=mode,  # type: ignore[arg-type]
        task=task,
        title=title,
        earlier=earlier,
        llm_url=llm_url,
        llm_model=llm_model,
        limits=LimitsMsg(
            model_calls=lim.model_calls,
            failed_in_a_row=lim.failed_in_a_row,
            same_call=lim.same_call,
            user_denials=lim.user_denials,
            seconds=lim.seconds,
            tokens=lim.tokens,
            input_tokens=lim.input_tokens,
        ),
        last_call_number=last_call,
        tasks_dir=str(store.task_dir(host.task_id)) if store is not None else "",
    )


def _close(process: BoxProcess) -> None:
    """End the box and let go of its handles and pipes (a long-running host runs many tasks)."""
    quietly(getattr(process, "close", process.kill))


def _run(host: BoxHost, spawn: Spawn, hello: Hello, task: str, resumed: bool) -> TaskResult | None:
    """Start the box, serve it, and end the record the way `LocalHost.finish` does. None: the box
    said the task cannot be resumed (`host._refusal` says why); nothing is recorded then."""
    try:
        process = spawn(host.task_id)
    except BaseException:  # the box could not be started: nothing ran, so nothing is kept
        if not resumed and host.store is not None:
            quietly(host.store.remove, host.task_id)
        raise
    reason: str | None = None
    interrupted = False
    try:
        reason = host.serve(process, hello)
    except KeyboardInterrupt:  # a second Ctrl+C: the box is ended at once
        interrupted = True
    finally:
        _close(process)
        host.private = host.inherited or host.executor.web.private_read
        quietly(host.executor.end_task)  # close the browser, delete its profile
    if host._refusal is not None:
        if host.refusal_deletes and host.store is not None:
            quietly(host.store.remove, host.task_id)
        return None
    result = host.result(reason)
    if interrupted:  # the counts stay the host's own (A155): only how it ended changes
        result = result.model_copy(
            update={"status": "cancelled", "reason": "interrupted by the user", "resumable": True}
        )
        if not host._can_resume():
            result = result.model_copy(update={"resumable": False})
    if host.store is not None:
        if result.resumable:
            quietly(host.store.set_state, host.task_id, "resumable", result.reason)
        else:  # the task is over: its folder, whatever the box put in it, is deleted
            quietly(host.store.remove, host.task_id)
    quietly(audit_end, host.executor.audit, host.task_id, result)
    return remember(
        host.executor.memory, host.registry, host.task_id, task or NO_TEXT, resumed, result,
        seen=host.every_row(), follow_up=host.follow_up,
    )  # fmt: skip


def run_task_boxed(
    spawn: Spawn,
    task: str,
    llm: ChatModel,
    executor: Executor,
    registry: ToolRegistry,
    limits: Limits = LIMITS,
    *,
    out: TextIO | None = None,
    clock: Callable[[], float] = time.monotonic,
    store: TaskStore | None = None,
    llm_url: str = "",
    llm_model: str = "",
    silence: float = BOX_SILENCE_S,
    grace: float = CANCEL_GRACE_S,
    earlier: str = "",
    private: bool = False,
) -> TaskResult:
    """`graph.run_task`, with the loop in a box. `spawn(task_id)` starts the box for this one task
    (a process whose stdin and stdout are the pipe). If it cannot be started the exception reaches
    the caller: the task does not run."""
    out = out if out is not None else sys.stdout
    task = scrub(task)
    task_id = new_task_id(store)
    lock = lock_task(store, task_id)
    try:
        host = BoxHost(
            executor,
            registry,
            llm,
            task_id,
            out,
            limits,
            clock,
            store,
            silence=silence,
            grace=grace,
            private=private,
            follow_up=bool(earlier),
        )
        if store is not None:  # its folder and its row: before the box exists
            store.register(task_id, task, private=private, follow_up=bool(earlier))
        hello = _hello(
            host,
            store,
            mode="new",
            task=task,
            title="",
            llm_url=llm_url,
            llm_model=llm_model,
            last_call=0,
            earlier=earlier,
        )
        result = _run(host, spawn, hello, task, resumed=False)
        if result is None:  # only a resume can be refused (`BoxHost._cannot` ends the box else)
            raise HostError("refused", "the box refused a new task")
        return result
    finally:
        if store is not None:
            quietly(store.release, lock, task_id)


def resume_task_boxed(
    spawn: Spawn,
    task_id: str,
    llm: ChatModel,
    executor: Executor,
    registry: ToolRegistry,
    store: TaskStore,
    limits: Limits = LIMITS,
    *,
    out: TextIO | None = None,
    clock: Callable[[], float] = time.monotonic,
    llm_url: str = "",
    llm_model: str = "",
    silence: float = BOX_SILENCE_S,
    grace: float = CANCEL_GRACE_S,
) -> TaskResult:
    """`graph.resume_task`, with the loop in a box. Raises `CannotResume` (the box says why, or the
    host does before it starts one)."""
    out = out if out is not None else sys.stdout
    row = store.get(task_id) if valid_id(task_id) else None
    if row is None:
        raise CannotResume(f"no saved task with the id {printable(task_id[:40])!r}")
    lock = lock_task(store, task_id)
    try:
        host = BoxHost(
            executor,
            registry,
            llm,
            task_id,
            out,
            limits,
            clock,
            store,
            silence=silence,
            grace=grace,
            private=row.private,
            follow_up=row.follow_up,
        )
        host._load_prior(executor.audit.task_rows(task_id))
        hello = _hello(
            host,
            store,
            mode="resume",
            task="",
            title=row.title,
            llm_url=llm_url,
            llm_model=llm_model,
            last_call=executor.audit.last_call_number(task_id),
        )
        result = _run(host, spawn, hello, row.task, resumed=True)
        if result is None:
            raise CannotResume(host._refusal or "the task cannot be resumed")
        return result
    finally:
        quietly(store.release, lock, task_id)
