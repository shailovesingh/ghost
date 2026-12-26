"""What runs inside the box: the agent loop, with no rights and no key (Phase 8b, D57).

`python -m ghost.box` reads one line from stdin (the host's `Hello`: which task, the limits, the one
folder it may write) and then runs the loop of `agent/graph.py` with a `PipeHost`, which sends every
question that is not about the conversation to the host as a JSON line on stdout and waits for the
answer on stdin. Nothing else leaves this process: in the real box (a Windows AppContainer with no
capabilities) there is no network, no file of the owner's and no environment to read.

Everything the host says is checked by the same Pydantic models the host uses; the host trusts none
of what this process says (see `agent/host.py`). Stray output is kept off the pipe: `sys.stdout` is
pointed at stderr before anything runs.
"""

from __future__ import annotations

import itertools
import json
import logging
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import IO, Any

from pydantic import BaseModel, ValidationError

from ghost.agent.errors import CannotResume, HostError
from ghost.agent.record import Limits, TaskResult
from ghost.agent.wire import (
    MAX_LINE,
    Answer,
    Ask,
    AuditCall,
    Begin,
    CancelMsg,
    Cannot,
    Chat,
    Claim,
    Commit,
    CommitResult,
    Counters,
    Facts,
    Finish,
    Hello,
    Message,
    PrepareResult,
    Say,
    Skipped,
)
from ghost.agent.wire import Prepare as PrepareReq
from ghost.llm import LLMError, Reply
from ghost.log import setup_logging

log = logging.getLogger("ghost.box")

_SLICE = 0.1


class PipeHost:
    """The loop's `Host`, spoken over the pipe. One request at a time per thread; replies are
    matched by id, so a request that was given up on (Stop) cannot mix up the next one."""

    def __init__(self, reader: IO[bytes], writer: IO[bytes]) -> None:
        self._reader, self._writer = reader, writer
        self._wlock = threading.Lock()
        self._ids = itertools.count(1)
        self._waiting: dict[int, tuple[threading.Event, list[Answer]]] = {}
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._gone = threading.Event()
        self._counters = Counters(private_read=False, vision_calls=0, vision_tokens=0)
        self._token: str | None = None
        self._asks = False
        self._last_call = 0
        threading.Thread(target=self._listen, daemon=True, name="ghost-box-reader").start()

    # -- the pipe ---------------------------------------------------------------------------------

    def _listen(self) -> None:
        """Host -> box: a cancel flag, and the answers."""
        try:
            while True:
                raw = self._reader.readline(MAX_LINE + 2)
                if not raw or len(raw) > MAX_LINE:
                    break
                try:
                    data = json.loads(raw)
                except (ValueError, RecursionError):
                    break
                if isinstance(data, dict) and "cancel" in data:
                    try:
                        CancelMsg.model_validate(data)
                    except ValidationError:
                        break
                    self._cancel.set()
                    continue
                try:
                    answer = Answer.model_validate(data)
                except ValidationError:
                    break
                with self._lock:
                    slot = self._waiting.get(answer.id)
                if slot is not None:
                    slot[1].append(answer)
                    slot[0].set()
        except (OSError, ValueError):
            pass
        self._gone.set()
        with self._lock:
            for event, _ in self._waiting.values():
                event.set()

    def _call(self, build: Any) -> Answer:
        """Send one request (`build(id)` makes the model) and wait for its answer."""
        req_id = next(self._ids)
        request: BaseModel = build(req_id)
        event: threading.Event = threading.Event()
        slot: tuple[threading.Event, list[Answer]] = (event, [])
        with self._lock:
            self._waiting[req_id] = slot
        try:
            data = json.dumps(
                request.model_dump(mode="json", exclude_unset=True), ensure_ascii=True
            ).encode("ascii")
            if len(data) > MAX_LINE:
                raise HostError("too_large", "a request was larger than the line cap")
            with self._wlock:
                try:
                    self._writer.write(data + b"\n")
                    self._writer.flush()
                except (OSError, ValueError) as e:
                    raise HostError("gone", "the host is not there any more") from e
            while not event.wait(_SLICE):
                if self._gone.is_set():
                    break
            if not slot[1]:
                raise HostError("gone", "the host is not there any more")
            answer = slot[1][0]
        finally:
            with self._lock:
                self._waiting.pop(req_id, None)
        if not answer.ok:
            kind, message = (answer.error.kind, answer.error.message) if answer.error else ("?", "")
            if kind.startswith("llm:"):
                raise LLMError(kind[4:], message)
            raise HostError(kind, message)
        return answer

    def _result(self, answer: Answer) -> dict[str, Any]:
        return answer.result or {}

    def _note(self, counters: Counters) -> None:
        self._counters = counters

    # -- the Host the loop uses -------------------------------------------------------------------

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    @property
    def private_read(self) -> bool:
        return self._counters.private_read

    @property
    def vision(self) -> tuple[int, int]:
        return self._counters.vision_calls, self._counters.vision_tokens

    def last_call_number(self) -> int:
        return self._last_call

    def begin(self, *, resumed: bool, private_read: bool) -> Facts:
        answer = self._call(
            lambda i: Begin(op="begin", id=i, resumed=resumed, private_read=private_read)
        )
        facts = Facts.model_validate(self._result(answer))
        self._counters = Counters(
            private_read=facts.private_read,
            vision_calls=facts.vision_calls,
            vision_tokens=facts.vision_tokens,
        )
        return facts

    def chat(self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]) -> Reply:
        answer = self._call(
            lambda i: Chat(
                op="chat",
                id=i,
                messages=[Message.model_validate(m) for m in messages],
                tools=list(tools),
            )
        )
        return Reply.model_validate(self._result(answer))

    def prepare(self, name: str, raw: str, n: int) -> PrepareResult:
        answer = self._call(lambda i: PrepareReq(op="prepare", id=i, name=name, raw=raw, n=n))
        result = PrepareResult.model_validate(self._result(answer))
        self._note(result.counters)
        self._token, self._asks = result.token, result.asks
        return result

    def holds(self, token: object) -> bool:
        return self._token is not None and token == self._token

    def needs_answer(self, token: object) -> bool:
        return self.holds(token) and self._asks

    def ask(self, token: str) -> None:
        answer = self._call(lambda i: Ask(op="ask", id=i, token=token))
        self._note(Counters.model_validate(self._result(answer)["counters"]))

    def commit(self, token: str) -> CommitResult | None:
        answer = self._call(lambda i: Commit(op="commit", id=i, token=token))
        self._token, self._asks = None, False
        done = self._result(answer).get("done")
        if done is None:
            return None
        result = CommitResult.model_validate(done)
        self._note(result.counters)
        return result

    def audit_call(self, n: int) -> dict[str, Any] | None:
        answer = self._call(lambda i: AuditCall(op="audit_call", id=i, n=n))
        return self._result(answer).get("row")

    def skipped(self, n: int, tool: str, args: str, why: str) -> None:
        self._call(
            lambda i: Skipped(
                op="skipped",
                id=i,
                n=n,
                tool=tool[:200],
                args=args[:1000],
                why=why,  # type: ignore[arg-type]
            )
        )

    def say(self, line: str) -> None:
        self._call(lambda i: Say(op="say", id=i, line=line[:20_000]))

    def end_task(self) -> None:
        """The browser and its profile are the host's: it closes them when the box ends."""

    def finish(self, result: TaskResult, *, task: str, resumed: bool) -> TaskResult:
        claim = Claim(
            status=result.status,
            summary=result.summary[:4000],
            reason=result.reason[:1000],
            answer_only=result.answer_only,
            evidence=result.evidence[:50],
            resumable=result.resumable,
        )
        self._call(lambda i: Finish(op="finish", id=i, claim=claim))
        return result

    def cannot(self, reason: str, *, delete: bool = False) -> None:
        self._call(lambda i: Cannot(op="cannot", id=i, reason=reason[:1000], delete=delete))


def _read_hello(stream: IO[bytes]) -> Hello:
    raw = stream.readline(MAX_LINE + 2)
    if not raw or len(raw) > MAX_LINE:
        raise SystemExit("the host sent no first line")
    return Hello.model_validate(json.loads(raw))


def main() -> int:
    # The pipe is the original stdout. Anything that prints goes to stderr instead.
    # A281: the reader thread may still be waiting on this pipe when Python shuts down, and it
    # holds the reader's lock then. With `sys.stdin.buffer` that ends the process with "Fatal Python
    # error: _enter_buffered_busy" (Python closes its own streams); this reader is not one of them.
    reader = open(sys.stdin.fileno(), "rb", closefd=False)  # noqa: SIM115 - lives as long as we do
    writer = sys.stdout.buffer
    sys.stdout = sys.stderr
    setup_logging("INFO")
    started = time.perf_counter()
    try:
        hello = _read_hello(reader)
    except (ValueError, ValidationError) as e:
        log.error("the first line is not a hello: %s", type(e).__name__)
        return 2
    from ghost.agent import graph  # LangGraph loads here, and only in this process
    from ghost.agent.store import BoxStore

    log.info("box started", extra={"seconds_to_hello": round(time.perf_counter() - started, 2)})
    host = PipeHost(reader, writer)
    host._last_call = hello.last_call_number
    store = BoxStore(Path(hello.tasks_dir)) if hello.tasks_dir else None
    limits = Limits(**hello.limits.model_dump())
    try:
        if hello.mode == "new":
            graph.run_new(
                hello.task,
                hello.task_id,
                host,
                limits,
                time.monotonic,
                store,
                hello.llm_url,
                hello.llm_model,
                earlier=hello.earlier,
            )
        else:
            if store is None:
                raise CannotResume("this task has no saved state")
            graph.run_resumed(
                hello.task_id,
                hello.title,
                host,
                store,
                limits,
                time.monotonic,
                hello.llm_url,
                hello.llm_model,
            )
    except CannotResume as e:
        host.cannot(str(e), delete=e.delete)
    except HostError as e:
        log.error("the host ended the conversation: %s (%s)", e.kind, e)
        return 3
    except Exception:
        log.exception("the box failed")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
