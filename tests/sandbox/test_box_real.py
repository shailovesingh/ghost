"""The agent loop in the real box (Phase 8b, `-m sandbox`, Windows only): a throwaway AppContainer
profile and folders under `tmp_path`. The same code, the same protocol and the same `BoxHost` as in
the default suite, but the process on the other end of the pipe is a real AppContainer process.
"""

import io
import json
import os
import socket
import subprocess
import sys
import textwrap
import time

import pytest
from conftest import make_env as make_env_for
from fake_llm import FakeLLM, call, finish, reply
from real_box import _real_box_fixture  # noqa: F401  (the fixture `real_box`)

from ghost import sandbox
from ghost.agent.host import resume_task_boxed, run_task_boxed
from ghost.agent.messages import agent_tool_names
from ghost.agent.store import TaskStore
from ghost.executor import CancelToken, Executor

pytestmark = [
    pytest.mark.sandbox,
    pytest.mark.skipif(sys.platform != "win32", reason="the box is a Windows AppContainer"),
]

# read at import: the autouse fixture removes GHOST_* variables from the environment of each test
WITH_NETWORK = os.environ.get("GHOST_TEST_NETWORK") == "1"


def world(tmp_path, real_box):
    (tmp_path / "w").mkdir()
    env = make_env_for(tmp_path / "w", desktop_apps=())
    env.executor.agent_tools = agent_tool_names(env.registry, env.settings)
    layout = real_box.layout(env.data)
    env.store = TaskStore(env.data)
    (env.root / "a.pdf").write_text("x")
    return env, layout


def spawner(layout, real_box, module="ghost.box", *args):
    return lambda task_id: sandbox.start_box(layout, real_box.sid, task_id, module, *args)


def run_probe(layout, real_box, task_id, *args, timeout=60):
    process = sandbox.start_box(layout, real_box.sid, task_id, "box_probe", *args)
    try:
        out = process.stdout.readline()
    finally:
        process.kill()
    return json.loads(out)


# --- a whole task ---------------------------------------------------------------------------


def test_a_task_with_a_fake_model_runs_in_the_real_box(tmp_path, real_box):
    env, layout = world(tmp_path, real_box)
    llm = FakeLLM(
        reply(call("fs__find_files", {"root": str(env.root), "pattern": "*.pdf"})),
        reply(call("fs__make_dir", {"path": str(env.root / "pdfs")})),
        reply(finish("done", "found it and made a folder", [1, 2])),
    )
    started = time.perf_counter()
    result = run_task_boxed(
        spawner(layout, real_box), "sort the pdfs", llm, env.executor, env.registry,
        out=io.StringIO(), store=env.store, llm_url="https://x.test/v1", llm_model="m",
    )  # fmt: skip
    seconds = time.perf_counter() - started
    assert result.status == "done", result
    assert (env.root / "pdfs").is_dir()
    assert [a.tool for a in result.actions] == ["fs.find_files", "fs.make_dir"]
    assert result.model_calls == 3
    print(f"\nreal box, three model calls, two tool calls: {seconds:.1f}s")


def test_a_stopped_task_is_resumed_in_the_real_box(tmp_path, real_box):
    env, layout = world(tmp_path, real_box)
    first = FakeLLM(
        reply(call("fs__make_dir", {"path": str(env.root / "one")})),
        reply(call("sys__info", {})),
        on_chat=lambda n: env.cancel.cancel() if n == 2 else None,
    )
    kw = {"llm_url": "https://x.test/v1", "llm_model": "m"}
    r1 = run_task_boxed(
        spawner(layout, real_box), "organise", first, env.executor, env.registry,
        out=io.StringIO(), store=env.store, **kw,
    )  # fmt: skip
    assert r1.status == "cancelled" and r1.resumable and r1.task_id
    second = Executor(
        env.registry, env.settings, env.audit, env.approver, cancel=CancelToken(),
        agent_tools=agent_tool_names(env.registry, env.settings),
    )  # fmt: skip
    r2 = resume_task_boxed(
        spawner(layout, real_box), r1.task_id, FakeLLM(reply(finish("done", "ok", [1]))),
        second, env.registry, env.store, out=io.StringIO(), **kw,
    )  # fmt: skip
    assert r2.status == "done", r2
    assert (env.root / "one").is_dir()


# --- what the box is and is not ---------------------------------------------------------------


def test_the_box_has_no_environment_and_cannot_start_a_process(tmp_path, real_box):
    env, layout = world(tmp_path, real_box)
    seen = run_probe(layout, real_box, "1a1a1a1a", "probe")
    assert not [k for k in seen["env"] if k.startswith(("GROQ_", "GHOST_"))]
    assert set(seen["env"]) <= {"SYSTEMROOT", "TEMP", "TMP", "LOCALAPPDATA"}
    assert not seen["child"].startswith("started"), seen["child"]


def test_the_checks_of_sandbox_check_with_their_control(
    tmp_path, real_box, monkeypatch, capsys, loopback
):
    env, layout = world(tmp_path, real_box)
    monkeypatch.setattr(
        sandbox,
        "prepare",
        lambda data_dir: (layout, real_box.sid, sandbox.RuntimeInfo(False, 0, 0, 0)),
    )
    monkeypatch.setenv("GHOST_DATA_DIR", str(env.data))
    monkeypatch.setenv("GHOST_ALLOWED_ROOTS", json.dumps([str(env.root)]))
    from ghost.__main__ import main
    from ghost.boxcheck import CHECKS
    from ghost.config import get_settings

    get_settings.cache_clear()
    assert main(["sandbox-check"]) == 0
    out = capsys.readouterr().out
    # an empty clipboard or a locked screen shows nothing in the control: "not shown", not "ok"
    assert out.count(" ok") + out.count("  not shown") == len(CHECKS) and "FAILED" not in out, out
    assert "read window titles" in out and out.count(" ok") >= 5
    assert "denied" in out and "allowed" in out
    assert not list(env.data.glob("sandbox-check-*"))  # the made-up file is deleted


def test_killing_the_host_kills_the_box(tmp_path, real_box):
    env, layout = world(tmp_path, real_box)
    script = tmp_path / "host.py"
    script.write_text(
        textwrap.dedent(
            f"""
            import sys, time
            from pathlib import Path
            sys.path.insert(0, {str(__file__.rsplit(chr(92), 1)[0])!r})
            from real_box import SharedRuntime
            from ghost import sandbox
            layout = SharedRuntime(Path({str(env.data)!r}), Path({str(real_box.runtime)!r}))
            box = sandbox.start_box(layout, {real_box.sid!r}, "1b1b1b1b", "box_probe", "linger")
            print(box.stdout.readline().decode().strip(), flush=True)
            time.sleep(120)
            """
        ),
        encoding="utf-8",
    )
    host = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, text=True)
    try:
        ready = host.stdout.readline().split()
        assert ready[:1] == ["READY"], ready
        box_pid = int(ready[1])
        assert _alive(box_pid)
    finally:
        host.kill()  # a real process kill: no cleanup runs in the host
        host.wait(10)
    deadline = time.monotonic() + 15
    while _alive(box_pid) and time.monotonic() < deadline:
        time.sleep(0.2)
    assert not _alive(box_pid), "the box outlived its host"


def _alive(pid: int) -> bool:
    out = subprocess.run(
        ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], capture_output=True, text=True
    ).stdout
    return f'"{pid}"' in out


def test_an_old_shared_file_is_split_and_each_box_can_use_its_own_part(tmp_path, real_box):
    import sqlite3

    from langgraph.checkpoint.sqlite import SqliteSaver

    (tmp_path / "w").mkdir()
    env = make_env_for(tmp_path / "w", desktop_apps=())
    layout = real_box.layout(env.data)
    a, b = "aaaaaaaa", "bbbbbbbb"
    with sqlite3.connect(env.data / "tasks.db") as conn:
        SqliteSaver(conn).setup()
        for tid in (a, b):
            conn.execute(
                "INSERT INTO checkpoints VALUES (?, '', 'c1', NULL, 'json', ?, ?)",
                (tid, b"s", b"{}"),
            )
        conn.execute(
            "CREATE TABLE ghost_tasks (task_id TEXT PRIMARY KEY, created TEXT NOT NULL,"
            " updated TEXT NOT NULL, title TEXT NOT NULL, state TEXT NOT NULL,"
            " reason TEXT NOT NULL DEFAULT '')"
        )
        conn.executemany(
            "INSERT INTO ghost_tasks VALUES (?, 't', 't', 'old', 'resumable', '')", [(a,), (b,)]
        )
    conn.close()
    store = TaskStore(env.data)  # the host splits it: copies are made by the host, after no grant
    assert not (env.data / "tasks.db").exists()
    # the folder is granted when its box starts, and the grant reaches the file the host made
    seen = run_probe(layout, real_box, a, "readdb", str(store.db_path(a)))
    assert seen["threads"] == [a]  # its own part only
    with sqlite3.connect(store.db_path(a)) as conn:  # the box wrote, the host reads
        assert conn.execute("PRAGMA user_version").fetchone() == (7,)


# --- the network (the orchestrator's, with the real provider host) -----------------------------


@pytest.mark.skipif(not WITH_NETWORK, reason="needs GHOST_TEST_NETWORK=1 (the orchestrator, D25)")
def test_the_box_cannot_reach_the_model_host_and_the_host_can(tmp_path, real_box, monkeypatch):
    import conftest

    monkeypatch.setattr(socket.socket, "connect", conftest._REAL_CONNECT)
    host = "api.groq.com"
    with socket.create_connection((host, 443), timeout=10):
        pass  # the control: this process can
    env, layout = world(tmp_path, real_box)
    code = (
        "import socket,json;"
        "r='allowed'\n"
        "try: socket.create_connection(('api.groq.com',443),timeout=5)\n"
        "except OSError as e: r='denied '+type(e).__name__\n"
        "print(json.dumps({'net': r}))"
    )
    (layout.runtime / "src" / "net_probe.py").write_text(code, encoding="utf-8")
    process = sandbox.start_box(layout, real_box.sid, "1c1c1c1c", "net_probe")
    try:
        answer = json.loads(process.stdout.readline())
    finally:
        process.kill()
    assert answer["net"].startswith("denied")
