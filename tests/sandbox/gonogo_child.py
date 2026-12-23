"""Runs inside the box for the go/no-go test (and, as the control, outside it). Not a test.

It reads one JSON line from stdin (what to try), tries the things the agent loop needs (imports,
a checkpoint database in WAL mode, JSON lines both ways) and the things the box must not do (read a
made-up file, reach 127.0.0.1), and writes one JSON line with what happened to stdout.
"""

import json
import os
import socket
import sys
import time

out: dict = {"python": sys.version.split()[0]}


def attempt(name, fn):
    started = time.perf_counter()
    try:
        out[name] = {"ok": True, "result": fn()}
    except BaseException as e:  # a failure is a result here, not a crash
        out[name] = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}
    out[name]["ms"] = round((time.perf_counter() - started) * 1000, 1)


def imports():
    import langgraph.checkpoint.sqlite  # noqa: F401
    import langgraph.graph  # noqa: F401
    import ormsgpack
    import pydantic
    import pydantic_core

    import ghost.agent.graph  # noqa: F401
    import ghost.llm  # noqa: F401  (imports the openai SDK)

    return {
        "pydantic": pydantic.VERSION,
        "pydantic_core": pydantic_core.__version__,
        "ormsgpack": ormsgpack.__version__,
        "graph_file": ghost.agent.graph.__file__.split("src")[-1],
    }


def checkpoint(db):
    import sqlite3
    from typing import Any, TypedDict

    from langgraph.checkpoint.sqlite import SqliteSaver
    from langgraph.graph import END, START, StateGraph

    class State(TypedDict, total=False):
        n: Any

    conn = sqlite3.connect(db, check_same_thread=False, timeout=10)
    mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
    saver = SqliteSaver(conn)
    graph = StateGraph(State)
    graph.add_node("step", lambda s: {"n": (s.get("n") or 0) + 1})
    graph.add_edge(START, "step")
    graph.add_edge("step", END)
    app = graph.compile(checkpointer=saver)
    config = {"configurable": {"thread_id": "gonogo"}}
    result = app.invoke({"n": 41}, config, durability="sync")
    saved = app.get_state(config).values
    other = conn.execute("SELECT count(*) FROM ghost_probe").fetchone()[0]  # the test's own table
    conn.close()
    return {"mode": mode, "result": result["n"], "reloaded": saved["n"], "rows_of_the_test": other}


cfg = json.loads(sys.stdin.readline())  # JSON line: host -> box
attempt("imports", imports)
attempt("checkpoint_wal", lambda: checkpoint(cfg["db"]))


def read_file(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def write_file(path):
    with open(path, "w") as f:
        return f.write("x")


attempt("read_made_up_file", lambda: read_file(cfg["secret_file"]) == "secret")
attempt("list_made_up_folder", lambda: len(os.listdir(os.path.dirname(cfg["secret_file"]))))
attempt("list_user_profile", lambda: len(os.listdir(cfg["home"])))
attempt("write_in_tasks_folder", lambda: write_file(os.path.join(cfg["tasks"], "box-wrote.txt")))
attempt(
    "write_in_runtime_folder", lambda: write_file(os.path.join(cfg["runtime"], "box-wrote.txt"))
)


def loopback():
    socket.create_connection(("127.0.0.1", cfg["port"]), timeout=3).close()
    return "connected"


attempt("connect_127_0_0_1", loopback)
out["env_keys"] = sorted(k for k in os.environ if k.upper().startswith(("GROQ", "GHOST")))
sys.stderr.write("stderr line from the child\n")
sys.stderr.flush()
print(json.dumps({"step": "result", "out": out}), flush=True)  # JSON line: box -> host
reply = json.loads(sys.stdin.readline())  # and one more line back from the host
print(json.dumps({"step": "echo", "got": reply}), flush=True)
