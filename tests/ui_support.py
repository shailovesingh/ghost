"""Shared pieces for the UI tests: a session wired to the real executor and the fake model, and a
way to read a WebSocket until a message of one kind has come."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from typing import Any

import anyio
from conftest import Env, make_env
from fake_llm import FakeLLM
from fake_mcp import World
from fake_search import FakeSearch
from starlette.testclient import TestClient

from ghost.agent.graph import resume_task, run_task
from ghost.agent.messages import agent_tool_names
from ghost.agent.store import TaskStore
from ghost.api.messages import summarize
from ghost.api.server import create_app
from ghost.api.session import Launch, UiSession
from ghost.executor import Executor

PORT = 48731  # the TestClient never opens a socket: any number does
HOST = f"127.0.0.1:{PORT}"
ORIGIN = f"http://{HOST}"
TOKEN = "T0kEn_for_tests-" + "x" * 28  # 43 characters, like a real one


@dataclass
class Ui:
    env: Env
    session: UiSession
    client: TestClient
    llm: FakeLLM | None
    launched: list[str]
    results: list

    def connect(self, *, hello: bool = True, origin: str = ORIGIN, host: str = HOST):
        """A context manager for a WebSocket that has (by default) said hello."""
        return _Connection(self, hello, origin, host)


class _Connection:
    def __init__(self, ui: Ui, hello: bool, origin: str, host: str) -> None:
        self.ui, self.hello, self.origin, self.host = ui, hello, origin, host

    def __enter__(self) -> Socket:
        # (the test client sets `Host: testserver` unless told otherwise)
        self.cm = self.ui.client.websocket_connect(
            "/ws", headers={"origin": self.origin, "host": self.host}
        )
        ws = self.cm.__enter__()
        sock = Socket(ws)
        if self.hello:
            sock.send({"type": "hello", "token": TOKEN})
        return sock

    def __exit__(self, *exc: object) -> None:
        self.cm.__exit__(*exc)


class Socket:
    """Reads messages in order and keeps what it has read (`seen`)."""

    def __init__(self, ws) -> None:
        self.ws, self.seen = ws, []

    def send(self, msg: dict[str, Any] | str) -> None:
        self.ws.send_text(msg if isinstance(msg, str) else json.dumps(msg))

    def next(self, seconds: float = 30.0) -> dict[str, Any]:
        """The next message; a test that waits for one that never comes fails instead of hanging."""

        async def receive():
            with anyio.fail_after(seconds):
                return await self.ws._send_rx.receive()

        message = self.ws.portal.call(receive)
        self.ws._raise_on_close(message)
        msg = json.loads(message["text"])
        self.seen.append(msg)
        return msg

    def until(self, kind: str) -> dict[str, Any]:
        """The first message of this type (the ones before it are in `seen`)."""
        while True:
            msg = self.next()
            if msg["type"] == kind:
                return msg

    def of(self, kind: str) -> list[dict[str, Any]]:
        return [m for m in self.seen if m["type"] == kind]


def make_launch(env: Env, llm: FakeLLM, launched: list, results: list, search=None) -> Launch:
    """What `ghost ui` does for a task, with the fake model: the real executor around the
    session's approver and cancel token, and the real `run_task`. Web searches go to `search` or
    a new fake, never to a real service."""

    def launch(task, cancel, approver, out, *, resume="", store=None, **follow_up):
        launched.append(task)
        executor = Executor(
            env.registry,
            env.settings,
            env.audit,
            approver,
            cancel=cancel,
            agent_tools=agent_tool_names(env.registry, env.settings),
            search=search or FakeSearch(),
        )
        if resume:
            results.append(resume_task(resume, llm, executor, env.registry, store, out=out))
        else:
            results.append(
                run_task(task, llm, executor, env.registry, out=out, store=store, **follow_up)
            )
        return results[-1]

    return launch


def ready_to_undo(session: UiSession, env: Env) -> None:
    """As in `ghost ui`: the session knows the settings, and its tasks are saved, so that a
    result has a task id."""
    launch, store = session._launch, TaskStore(env.data)
    session._settings = env.settings
    session._launch = lambda *a, **kw: launch(*a, **{"store": store, **kw})


def make_ui(
    tmp_path,
    llm: FakeLLM | None = None,
    *,
    launch: Launch | None = None,
    timeout: float = 120.0,
    world: World | None = None,  # connected services, as `ghost ui` has them
) -> Ui:
    """A session on the real executor with `llm`, or on a `launch` of the test's own."""
    env = make_env(tmp_path, desktop_apps=(), settings_kw={"tavily_api_key": "made-up-search-key"})
    launched: list[str] = []
    results: list = []
    launch = launch or make_launch(env, llm, launched, results)
    connections = {}
    if world:
        connections = {"settings": env.settings, "services": world.services(env.data)}
    session = UiSession(summarize(env.settings), launch, approval_timeout=timeout, **connections)
    client = TestClient(create_app(session, TOKEN, PORT), base_url=ORIGIN)
    return Ui(env, session, client, llm, launched, results)


def wait_until_idle(session: UiSession, seconds: float = 10.0) -> None:
    done = threading.Event()

    def poll() -> None:
        while session.running:
            threading.Event().wait(0.02)
        done.set()

    threading.Thread(target=poll, daemon=True).start()
    assert done.wait(seconds), "the task did not end"
