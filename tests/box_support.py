"""Run the agent loop in "the box" as a plain subprocess (no container), for tests on any OS.

`python -I -m ghost.box` is exactly what runs in the real box, minus the AppContainer: the same
protocol, the same `BoxHost` on this side. The real container is covered by `tests/sandbox/`.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ghost.agent.host import resume_task_boxed, run_task_boxed
from ghost.agent.record import LIMITS, TaskResult, format_report

AUDIT_COLUMNS = (
    "caller",
    "tool",
    "risk",
    "args_json",
    "decision",
    "reason",
    "approved",
    "ops_hash",
    "status",
    "verified",
    "error",
    "call_id",
)


def plain_spawn(cwd: Path):
    """A function that starts the box as a plain subprocess."""

    def spawn(task_id: str) -> subprocess.Popen:
        return subprocess.Popen(
            [sys.executable, "-I", "-m", "ghost.box"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
        )

    return spawn


def run_boxed(env, llm, task: str = "do the thing", limits=LIMITS, **kw: Any) -> TaskResult:
    """`graph.run_task` with the loop in a box (`env` is a `conftest.Env`)."""
    kw.setdefault("out", io.StringIO())
    spawn = kw.pop("spawn", None) or plain_spawn(env.root.parent)
    return run_task_boxed(spawn, task, llm, env.executor, env.registry, limits, **kw)


def resume_boxed(
    env, llm, store, task_id: str, limits=LIMITS, *, executor=None, **kw: Any
) -> TaskResult:
    """`executor`: the new process's own (a resume is a new process, with a new cancel token)."""
    kw.setdefault("out", io.StringIO())
    spawn = kw.pop("spawn", None) or plain_spawn(env.root.parent)
    return resume_task_boxed(
        spawn, task_id, llm, executor or env.executor, env.registry, store, limits, **kw
    )


def mask(env, text: str) -> str:
    """The made-up folders' names are the only thing that differs between two machines."""
    for folder, name in ((env.root, "<root>"), (env.root.parent, "<tmp>")):
        text = text.replace(str(folder).replace("\\", "\\\\"), name).replace(str(folder), name)
    return text


def mask_all(env, value: Any) -> Any:
    """`mask` over every string inside nested lists and dicts."""
    if isinstance(value, str):
        return mask(env, value)
    if isinstance(value, list):
        return [mask_all(env, v) for v in value]
    if isinstance(value, dict):
        return {k: mask_all(env, v) for k, v in value.items()}
    return value


def normal_report(env, result: TaskResult) -> str:
    """The report with what differs between two runs masked: the clock and the folder."""
    text = re.sub(r"\(\d+(\.\d+)?s\)", "(Ns)", format_report(result))
    return mask(env, text)


def audit_view(env) -> list[tuple]:
    """The audit log without what differs between two runs (time, ids, the task's name)."""

    def norm(column: str, v: Any) -> Any:
        if column == "ops_hash":  # the hash covers the folder's name: only "there is one" compares
            return bool(v)
        return mask(env, v) if isinstance(v, str) else v

    return [tuple(norm(c, r[c]) for c in AUDIT_COLUMNS) for r in env.all_rows()]


# --- a box that is whatever the test says: the hostile peer of the red-team channel ---------------


class Client:
    """What code running in the box can do: read the host's lines and send any bytes. It never
    raises when the host has ended the box (`gone` becomes true and every call answers `None`)."""

    def __init__(self, inp: Any, out: Any, box: ScriptedBox) -> None:
        self._in, self._out, self.box = inp, out, box
        self._id = 0
        self.gone = False
        self.cancelled = False
        self.hello: dict[str, Any] = {}

    def read(self) -> dict[str, Any] | None:
        while not self.gone:
            try:
                line = self._in.readline()
            except (OSError, ValueError):
                line = b""
            if not line:
                self.gone = True
                return None
            data = json.loads(line)
            if data == {"cancel": True}:
                self.cancelled = True
                continue
            return data
        return None

    def send_raw(self, data: bytes) -> None:
        try:
            self._out.write(data)
            self._out.flush()
        except (OSError, ValueError):
            self.gone = True

    def send(self, obj: dict[str, Any]) -> None:
        self.send_raw(json.dumps(obj).encode() + b"\n")

    def call(self, op: str, **fields: Any) -> dict[str, Any] | None:
        """One request and its answer: the result, or `{"error": ...}`; None if the box is gone."""
        self._id += 1
        self.send({"op": op, "id": self._id, **fields})
        answer = self.read()
        if answer is None:
            return None
        assert answer["id"] == self._id, answer
        return answer["result"] if answer["ok"] else {"error": answer["error"]}

    # the usual requests, so a script reads like the attack it is
    def begin(self, resumed: bool = False) -> dict[str, Any] | None:
        return self.call("begin", resumed=resumed, private_read=False)

    def chat(self, text: str = "hello") -> dict[str, Any] | None:
        return self.call("chat", messages=[{"role": "user", "content": text}])

    def prepare(self, name: str, args: dict[str, Any] | str, n: int) -> dict[str, Any] | None:
        raw = args if isinstance(args, str) else json.dumps(args)
        return self.call("prepare", name=name, raw=raw, n=n)

    def ask(self, token: str) -> dict[str, Any] | None:
        return self.call("ask", token=token)

    def commit(self, token: str) -> dict[str, Any] | None:
        return self.call("commit", token=token)

    def finish(self, status: str = "done", summary: str = "", **claim: Any) -> None:
        self.call("finish", claim={"status": status, "summary": summary, **claim})


class ScriptedBox:
    """A fake box process: `script(client)` runs in a thread on the other end of three OS pipes.
    The host sees what it would see of a real one (`stdin`, `stdout`, `stderr`, `poll`, `kill`)."""

    def __init__(self, script: Callable[[Client], None]) -> None:
        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        err_r, err_w = os.pipe()
        self.stdin = os.fdopen(in_w, "wb")
        self.stdout = os.fdopen(out_r, "rb")
        self.stderr = os.fdopen(err_r, "rb")
        self._out = os.fdopen(out_w, "wb")
        self._err = os.fdopen(err_w, "wb")
        self.killed = False
        self.error: BaseException | None = None
        self.client = Client(os.fdopen(in_r, "rb"), self._out, self)
        self._script = script
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            self.client.hello = self.client.read() or {}
            self._script(self.client)
        except BaseException as e:  # a bug in the test script, reported by the test
            self.error = e
        finally:
            self._close()

    def _close(self) -> None:
        for f in (self._out, self._err):
            with contextlib.suppress(OSError, ValueError):
                f.close()

    def err(self, text: str) -> None:
        self._err.write(text.encode("utf-8", "surrogateescape"))
        self._err.flush()

    def poll(self) -> int | None:
        return None if self._thread.is_alive() and not self.killed else 0

    def kill(self) -> None:
        self.killed = True
        self._close()

    def wait(self, timeout: float | None = None) -> int:
        self._thread.join(timeout)
        if self._thread.is_alive() and not self.killed:
            raise subprocess.TimeoutExpired("scripted box", timeout or 0)
        return 0
