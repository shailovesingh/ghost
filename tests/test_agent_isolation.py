"""LangGraph is contained (plan section 7): one module imports it, nothing imports LangChain,
tracing never starts, and `ghost tasks` does not even load it."""

import json
import os
import re
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

SRC = Path(__file__).parent.parent / "src"
CHILD = Path(__file__).parent / "helpers" / "agent_child.py"


def test_only_the_graph_module_imports_langgraph_and_nothing_imports_langchain():
    pattern = re.compile(r"^\s*(?:from|import)\s+(langgraph|langchain\w*|langsmith)\b", re.M)
    found = {}
    for path in SRC.rglob("*.py"):
        for m in pattern.finditer(path.read_text(encoding="utf-8")):
            found.setdefault(m.group(1), set()).add(path.relative_to(SRC).as_posix())
    assert found == {"langgraph": {"ghost/agent/graph.py"}}


def _run(code: str, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess:
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("GHOST_", "GROQ_"))}
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=cwd,
        env={**clean, **env, "PYTHONPATH": str(SRC)},
        timeout=120,
    )


def test_tasks_info_and_audit_do_not_load_langgraph(tmp_path):
    code = (
        "import sys\n"
        "from ghost.__main__ import main\n"
        "main(['tasks']); main(['info', '--json']); main(['audit'])\n"
        "print('LOADED' if any(m.split('.')[0] in ('langgraph', 'langchain_core', 'langsmith') "
        "for m in sys.modules) else 'LAZY')\n"
    )
    done = _run(code, {"GHOST_DATA_DIR": str(tmp_path / "d")}, tmp_path)
    assert done.stdout.strip().splitlines()[-1] == "LAZY", done.stderr[-500:]


class Listener:
    """A server on 127.0.0.1 that counts who connects (it never answers)."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self.connections = 0
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            conn.close()

    def close(self):
        self.sock.close()


def _tracing_env(port: int) -> dict[str, str]:
    url = f"http://127.0.0.1:{port}"
    return {
        "LANGSMITH_TRACING": "true",
        "LANGSMITH_API_KEY": "lsv2_not_a_real_key",
        "LANGSMITH_ENDPOINT": url,
        "LANGCHAIN_TRACING_V2": "true",
        "LANGCHAIN_API_KEY": "lsv2_not_a_real_key",
        "LANGCHAIN_ENDPOINT": url,
        "LANGGRAPH_SOMETHING": "1",
    }


_BARE = """
import time
from typing import TypedDict
from langgraph.graph import StateGraph, START, END
class S(TypedDict, total=False):
    n: int
g = StateGraph(S)
g.add_node("a", lambda s: {"n": 1})
g.add_edge(START, "a"); g.add_edge("a", END)
g.compile().invoke({"n": 0})
time.sleep(2)
"""


def test_the_control_langgraph_alone_does_try_to_reach_the_tracing_service(tmp_path):
    """Without Ghost's switch-off the same variables make LangGraph connect: so the test below
    proves something."""
    server = Listener()
    try:
        _run(_BARE, _tracing_env(server.port), tmp_path)
    finally:
        server.close()
    if server.connections == 0:
        pytest.skip("this LangGraph version made no connection even with tracing on")


def test_ghost_clears_the_tracing_variables_and_no_connection_is_made(tmp_path):
    server = Listener()
    try:
        code = (
            "import os, json, time\n"
            "import ghost.agent.graph\n"
            "left = sorted(k for k in os.environ if k.upper().startswith(('LANGSMITH_',"
            " 'LANGCHAIN_', 'LANGGRAPH_')))\n"
            "print(json.dumps({k: os.environ[k] for k in left}))\n"
            + _BARE.replace("import time\n", "")
        )
        done = _run(code, _tracing_env(server.port), tmp_path)
    finally:
        server.close()
    assert done.returncode == 0, done.stderr[-800:]
    left = json.loads(done.stdout.strip().splitlines()[0])
    assert left == {
        "LANGCHAIN_TRACING_V2": "false",
        "LANGGRAPH_STRICT_MSGPACK": "true",
        "LANGSMITH_TRACING": "false",
    }
    assert server.connections == 0


def test_a_whole_task_with_tracing_variables_set_makes_no_connection(tmp_path):
    server = Listener()
    cfg = {
        "root": str(tmp_path / "root"),
        "data": str(tmp_path / "data"),
        "log": str(tmp_path / "log"),
        "mode": "run",
        "kill": None,
        "task_id": None,
        "deny": False,
        "script": [{"calls": [["sys__info", {}]]}, {"finish": "done"}],
    }
    (tmp_path / "root").mkdir()
    try:
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("GHOST_", "GROQ_"))}
        done = subprocess.run(
            [sys.executable, str(CHILD), json.dumps(cfg)],
            capture_output=True,
            text=True,
            cwd=tmp_path,
            env={**clean, **_tracing_env(server.port), "PYTHONPATH": str(SRC)},
            timeout=120,
        )
        threading.Event().wait(1.5)  # a tracing client sends in the background
    finally:
        server.close()
    assert done.returncode == 0, done.stderr[-800:]
    assert json.loads(done.stdout.strip().splitlines()[-1])["status"] == "done"
    assert server.connections == 0
