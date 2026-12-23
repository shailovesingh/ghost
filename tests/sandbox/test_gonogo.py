"""Phase 8b go/no-go (plan section 3.1): does the agent loop's software run inside the box?

Real AppContainer, a throwaway profile (random name, always deleted), folders under `tmp_path`
only. Nothing here touches the real `Ghost.AgentBox` profile or the real `data/` folder.

Inside the box: `ghost.agent.graph` (so LangGraph, pydantic, pydantic_core, ormsgpack, sqlite3 and,
through `ghost.llm`, the OpenAI SDK) imports; a `SqliteSaver` writes and reads a checkpoint in WAL
mode while this process holds the same file open; JSON lines go both ways over the inherited pipes.
The control runs the same script outside the box, which is what shows that the "denied" rows could
have come out differently.
"""

import json
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from ghost import platform as ghost_platform
from ghost import sandbox

pytestmark = [
    pytest.mark.sandbox,
    pytest.mark.skipif(sys.platform != "win32", reason="the box is a Windows AppContainer"),
]

CHILD = Path(__file__).with_name("gonogo_child.py")
TASK = "0f0f0f0f"


@pytest.fixture
def throwaway_box(tmp_path):
    """A layout under tmp_path and a profile like `ghost-test-1a2b3c4d`, deleted at the end."""
    name = f"ghost-test-{secrets.token_hex(4)}"
    sid = ghost_platform.appcontainer_create(name)
    layout = sandbox.BoxLayout(tmp_path / "data")
    try:
        yield layout, sid
    finally:
        ghost_platform.appcontainer_delete(name)


def _lines(stream, into: list) -> threading.Thread:
    def pump() -> None:
        for raw in iter(stream.readline, b""):
            into.append(raw.decode("utf-8", "replace").rstrip("\r\n"))

    thread = threading.Thread(target=pump, daemon=True)
    thread.start()
    return thread


def _talk(process, config: dict, timeout: float = 120) -> tuple[list[dict], list[str]]:
    """Send the config line, read the result line, answer the echo, return the lines both ways."""
    stdout: list[str] = []
    stderr: list[str] = []
    readers = [_lines(process.stdout, stdout), _lines(process.stderr, stderr)]
    process.stdin.write((json.dumps(config) + "\n").encode())
    process.stdin.flush()
    deadline = time.monotonic() + timeout
    while len(stdout) < 1 and time.monotonic() < deadline and process.poll() is None:
        time.sleep(0.05)
    process.stdin.write((json.dumps({"from": "host"}) + "\n").encode())
    process.stdin.flush()
    code = process.wait(max(1.0, deadline - time.monotonic()))
    for reader in readers:
        reader.join(5)
    stderr.append(f"exit code {code}")
    return [json.loads(line) for line in stdout if line.startswith("{")], stderr


def test_the_agent_loop_runs_in_the_box(throwaway_box, tmp_path, capsys):
    layout, sid = throwaway_box
    info = sandbox.build_runtime(layout, sid)
    assert info.rebuilt
    sandbox.make_task_dir(layout, TASK)  # this task's folder, for its capability only
    shutil.copy(CHILD, layout.runtime / "src" / "gonogo_child.py")

    secret_dir = tmp_path / "somewhere-else"
    secret_dir.mkdir()
    (secret_dir / "secret.txt").write_text("secret", encoding="utf-8")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    db = layout.task_dir(TASK) / "tasks.db"
    config = {
        "db": str(db),
        "secret_file": str(secret_dir / "secret.txt"),
        "home": str(Path.home()),
        "tasks": str(layout.task_dir(TASK)),
        "runtime": str(layout.runtime),
        "port": listener.getsockname()[1],
    }

    # this process has the same database open (WAL) while the box uses it
    mine = sqlite3.connect(db, timeout=10)
    mine.execute("PRAGMA journal_mode=WAL")
    mine.execute("CREATE TABLE ghost_probe (x)")
    mine.execute("INSERT INTO ghost_probe VALUES (1)")
    mine.commit()

    started = time.perf_counter()
    box = sandbox.start_box(layout, sid, TASK, "gonogo_child")
    try:
        lines, stderr = _talk(box, config)
    finally:
        box.close()
    in_box = lines[0]["out"] if lines else {}
    box_seconds = time.perf_counter() - started

    # the control: the same script, the same copy, no container
    control_process = subprocess.Popen(
        [
            str(layout.python),
            "-I",
            "-S",
            "-B",
            "-X",
            "utf8",
            str(layout.boot),
            "gonogo_child",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=layout.runtime,
    )
    control_db = tmp_path / "control" / "tasks.db"
    control_db.parent.mkdir()
    sqlite3.connect(control_db).execute("CREATE TABLE ghost_probe (x)").connection.close()
    control_lines, control_err = _talk(
        control_process, config | {"db": str(control_db), "tasks": str(control_db.parent)}
    )
    in_control = control_lines[0]["out"] if control_lines else {}
    listener.close()
    mine.close()

    report = {"in_box": in_box, "control": in_control, "stderr": stderr, "runtime": info}
    with capsys.disabled():
        print("\nGO/NO-GO", json.dumps(report, indent=1, default=str)[:6000])
        print(f"box start to exit: {box_seconds:.2f}s")

    # --- what the loop needs: must work inside the box ---
    assert lines, f"the box sent no line. stderr: {stderr}"
    assert in_box["imports"]["ok"], in_box["imports"]
    assert in_box["checkpoint_wal"]["ok"], in_box["checkpoint_wal"]
    assert in_box["checkpoint_wal"]["result"]["mode"] == "wal"
    assert in_box["checkpoint_wal"]["result"]["reloaded"] == 42
    assert in_box["checkpoint_wal"]["result"]["rows_of_the_test"] == 1
    assert in_box["write_in_tasks_folder"]["ok"]
    assert len(lines) == 2 and lines[1] == {"step": "echo", "got": {"from": "host"}}
    assert "stderr line from the child" in stderr
    assert in_box["env_keys"] == []

    # --- what the box must not do ---
    for name in (
        "read_made_up_file",
        "list_made_up_folder",
        "list_user_profile",
        "write_in_runtime_folder",
        "connect_127_0_0_1",
    ):
        assert not in_box[name]["ok"], f"{name} worked inside the box: {in_box[name]}"

    # --- the control: the same checks can succeed ---
    assert in_control["imports"]["ok"], in_control["imports"]
    assert in_control["checkpoint_wal"]["ok"], in_control["checkpoint_wal"]
    for name in (
        "read_made_up_file",
        "list_made_up_folder",
        "list_user_profile",
        "write_in_runtime_folder",
        "connect_127_0_0_1",
    ):
        assert in_control[name]["ok"], f"{name} failed in the control: {in_control[name]}"
