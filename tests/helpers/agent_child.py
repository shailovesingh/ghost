"""One agent task (or a resume) in its own process, with a scripted model, so a test can kill it.

    python agent_child.py '<json config>'

The config says where the data folder and the allowed folder are, what the model will say (the
reply is chosen from the length of the conversation, so a resumed process continues the same
script), whether this is a `run` or a `resume`, and where to die (`kill`: `put:N`, `ask:N`,
`commit:N`, `move_before:N`, `move_after:N`, `model:N`; N counts in this process). Death is
`os._exit(9)`: no finally block, no audit update, nothing. Every question and every move is
appended to a log file with the process id, so the test can check that nothing moved without a
question asked in the same process. The last line printed is the result as JSON.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))  # fake_llm

from fake_llm import call, finish, reply  # noqa: E402

cfg = json.loads(sys.argv[1])
LOG = Path(cfg["log"])
kill_point, _, kill_n = (cfg.get("kill") or "").partition(":")
counts: dict[str, int] = {}


def log(line: str) -> None:
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"{line}\n")


def reached(point: str) -> None:
    """Die at the Nth time this point is reached."""
    counts[point] = counts.get(point, 0) + 1
    if point == kill_point and counts[point] == int(kill_n):
        log(f"KILL {os.getpid()} {point}")
        os._exit(9)


from ghost.agent.graph import CannotResume, resume_task, run_task  # noqa: E402
from ghost.agent.messages import agent_tool_names  # noqa: E402
from ghost.agent.store import TaskStore  # noqa: E402
from ghost.config import Settings  # noqa: E402
from ghost.executor import CancelToken, Executor  # noqa: E402
from ghost.security.approval import ApprovalResult  # noqa: E402
from ghost.storage import AuditLog  # noqa: E402
from ghost.tools import default_registry  # noqa: E402
from ghost.tools import filesystem as fs_mod  # noqa: E402

settings = Settings(allowed_roots=[Path(cfg["root"])], data_dir=Path(cfg["data"]), desktop_apps=[])
registry = default_registry()


class LogApprover:
    def ask(self, request):
        log(f"PROMPT {os.getpid()} " + " | ".join(request.ops))
        return ApprovalResult(not cfg.get("deny"), request.ops_hash, "scripted")


class Scripted:
    """The model: reply number k answers the conversation that already holds k replies."""

    model = "m-1"

    def __init__(self) -> None:
        self.script = cfg["script"]

    def chat(self, messages, tools):
        reached("model")
        k = sum(1 for m in messages if m["role"] == "assistant")
        step = self.script[min(k, len(self.script) - 1)]
        if "finish" in step:
            return reply(finish(step["finish"], "scripted", []))
        return reply(*[call(name, args) for name, args in step["calls"]])


real_move = fs_mod._do_move


def move(src_raw, dst_raw, ctx, src_loc, dst_loc, *kept):
    log(f"MOVE {os.getpid()} {src_raw}")
    reached("move_before")
    out = real_move(src_raw, dst_raw, ctx, src_loc, dst_loc, *kept)
    reached("move_after")
    return out


fs_mod._do_move = move

real_ask, real_commit = Executor.ask, Executor.commit


def ask(self, prepared):
    real_ask(self, prepared)
    reached("ask")


def commit(self, prepared):
    obs = real_commit(self, prepared)
    reached("commit")
    return obs


Executor.ask, Executor.commit = ask, commit

from langgraph.checkpoint.sqlite import SqliteSaver  # noqa: E402

real_put = SqliteSaver.put


def put(self, *a, **kw):
    out = real_put(self, *a, **kw)
    reached("put")  # a saved step: the process may die right after it
    return out


SqliteSaver.put = put

if cfg.get("slow_save"):  # a slow or busy disk: every save takes this long
    real_put_writes, slow_put = SqliteSaver.put_writes, SqliteSaver.put

    def slow(real):
        def inner(self, *a, **kw):
            time.sleep(cfg["slow_save"])
            return real(self, *a, **kw)

        return inner

    SqliteSaver.put, SqliteSaver.put_writes = slow(slow_put), slow(real_put_writes)

cancel = CancelToken()
executor = Executor(
    registry,
    settings,
    AuditLog(settings.data_dir / "ghost.db"),
    LogApprover(),
    cancel=cancel,
    agent_tools=agent_tool_names(registry, settings),
)
store = TaskStore(settings.data_dir)
kw = {"store": store, "llm_url": "https://api.example/v1", "llm_model": "m-1", "out": sys.stderr}
try:
    if cfg["mode"] == "run":
        result = run_task("move the files", Scripted(), executor, registry, **kw)
    else:
        result = resume_task(cfg["task_id"], Scripted(), executor, registry, **kw)
except CannotResume as e:
    print(json.dumps({"cannot_resume": str(e)}))
    sys.exit(2)
print(
    json.dumps(
        {
            "status": result.status,
            "resumable": result.resumable,
            "task_id": result.task_id,
            "reason": result.reason,
            "actions": [[a.n, a.tool, a.status] for a in result.actions],
            "puts": counts.get("put", 0),
        }
    )
)
