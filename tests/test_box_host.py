"""The agent loop in the box (a plain subprocess here) and in the process leave the same record
(Phase 8b, D57). Each scenario runs twice on two made-up machines, once through `run_task`
(`LocalHost`) and once through `run_task_boxed` with `python -m ghost.box` (`BoxHost`); the
report and the audit log must be equal. The real AppContainer is tested in `tests/sandbox/`."""

import io
import json
import re
import subprocess
import sys

import pytest
from box_support import audit_view, mask_all, normal_report, plain_spawn, resume_boxed, run_boxed
from conftest import FakeApprover, make_env
from fake_llm import FakeLLM, api_error, call, finish, reply

from ghost.agent.graph import resume_task, run_task
from ghost.agent.messages import agent_tool_names
from ghost.agent.record import Limits
from ghost.agent.store import TaskStore
from ghost.executor import CancelToken, Executor
from ghost.security.approval import visible

URL, MODEL = "https://api.example/v1", "m-1"


class _CtrlC(FakeApprover):
    """The owner presses Ctrl+C at the prompt: the console's `input()` raises."""

    def ask(self, request):
        raise KeyboardInterrupt


def make(tmp_path, name, approve=True, approver=None):
    (tmp_path / name).mkdir()
    env = make_env(tmp_path / name, desktop_apps=())
    env.approver.approve = approve
    if approver == "interrupt":
        env.executor.approver = _CtrlC()
    env.executor.agent_tools = agent_tool_names(env.registry, env.settings)
    (env.root / "a.pdf").write_text("x")
    (env.root / "notes.txt").write_text("some notes")
    return env


def d(e, name):
    return str(e.root / name)


SCENARIOS = {
    "found_and_done": (
        lambda e: FakeLLM(
            reply(call("fs__find_files", {"root": str(e.root), "pattern": "*.pdf"})),
            reply(finish("done", "found one pdf", [1])),
        ),
        {},
    ),
    "approved_change": (
        lambda e: FakeLLM(
            reply(call("fs__make_dir", {"path": d(e, "new")})),
            reply(finish("done", "made it", [1])),
        ),
        {},
    ),
    "owner_says_no": (
        lambda e: FakeLLM(
            reply(call("fs__make_dir", {"path": d(e, "new")})),
            reply(finish("needs_user", "you said no")),
        ),
        {"approve": False},
    ),
    "three_denials": (
        lambda e: FakeLLM(
            *(reply(call("fs__make_dir", {"path": d(e, f"n{i}")})) for i in range(5)),
            reply(finish("failed", "no")),
        ),
        {"approve": False},
    ),
    "outside_the_roots": (
        lambda e: FakeLLM(
            reply(call("fs__read_text", {"path": str(e.outside / "x.txt")})),
            reply(finish("failed", "denied")),
        ),
        {},
    ),
    "read_asks_for_the_agent": (
        lambda e: FakeLLM(
            reply(call("fs__read_text", {"path": d(e, "notes.txt")})),
            reply(finish("done", "read it", [1])),
        ),
        {},
    ),
    "bad_arguments": (
        lambda e: FakeLLM(
            reply(call("fs__make_dir", "{not json")),
            reply(call("no__such_tool", {})),
            reply(finish("failed", "stuck")),
        ),
        {},
    ),
    "claim_without_evidence_for_a_change": (
        lambda e: FakeLLM(
            reply(finish("done", "I did it", [77])), reply(finish("failed", "no evidence"))
        ),
        {},
    ),
    "a_refused_finish": (  # A185: both sides count the request as an estimate
        lambda e: FakeLLM(
            reply(finish("done", "x"), tokens=0).model_copy(update={"refused": True})
        ),
        {},
    ),
    "the_model_fails": (lambda e: FakeLLM(api_error("auth", "HTTP 401: bad key")), {}),
    "the_model_limit": (
        lambda e: FakeLLM(
            reply(call("sys__info", {})),
            reply(call("fs__list_dir", {"path": str(e.root)})),
            reply(call("fs__file_info", {"path": d(e, "a.pdf")})),
        ),
        {"limits": Limits(model_calls=2)},
    ),
    "stop_pressed": (
        lambda e: FakeLLM(
            reply(call("sys__info", {})),
            reply(call("fs__list_dir", {"path": str(e.root)})),
            on_chat=lambda n: e.cancel.cancel() if n == 2 else None,
        ),
        {},
    ),
    "a_batch_of_moves": (
        lambda e: FakeLLM(
            reply(
                call(
                    "fs__move_batch",
                    {"moves": [{"src": d(e, "a.pdf"), "dst": d(e, "b.pdf")}]},
                )
            ),
            reply(finish("done", "moved", [1])),
        ),
        {},
    ),
}


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_the_box_and_the_process_leave_the_same_record(tmp_path, scenario):
    build, opts = SCENARIOS[scenario]
    local, boxed = (make(tmp_path, n, opts.get("approve", True)) for n in ("local", "boxed"))
    lim = opts.get("limits", {})
    kw = {"limits": lim} if lim else {}
    r1 = run_task("t", build(local), local.executor, local.registry, out=io.StringIO(), **kw)
    r2 = run_boxed(boxed, build(boxed), "t", **kw)
    assert r1.status == r2.status
    assert normal_report(local, r1) == normal_report(boxed, r2)
    assert audit_view(local) == audit_view(boxed)
    # the `task.end` row (the host's own numbers) has the same counts too
    ends = [json_of(e) for e in (local, boxed)]
    assert ends[0] == ends[1]


def test_ctrl_c_at_the_prompt_ends_the_same_way_and_the_report_follows_the_row(tmp_path):
    """The one place the two reports differ on purpose (A147): the loop in the process had written
    "it may have run partly or fully" before it asked, and a Ctrl+C leaves that line as it is; the
    host knows the call never ran and its record says `cancelled`, so that is what it reports."""
    local, boxed = (make(tmp_path, n, approver="interrupt") for n in ("local", "boxed"))
    build, _ = SCENARIOS["approved_change"]
    kw = {"store": None, "llm_url": URL, "llm_model": MODEL}
    r1 = run_task(
        "t", build(local), local.executor, local.registry, out=io.StringIO(),
        **(kw | {"store": TaskStore(local.data)}),
    )  # fmt: skip
    r2 = run_boxed(boxed, build(boxed), "t", **(kw | {"store": TaskStore(boxed.data)}))
    assert (r1.status, r1.resumable) == (r2.status, r2.resumable) == ("cancelled", True)
    assert audit_view(local) == audit_view(boxed)  # the same rows: one cancelled call, one end
    assert [a.status for a in r1.actions] == ["interrupted"]
    assert [a.status for a in r2.actions] == ["cancelled"]
    assert not (boxed.root / "new").exists() and not (local.root / "new").exists()


def json_of(env):
    row = [r for r in env.all_rows() if r["tool"] == "task.end"][-1]
    usage = json.loads(row["args_json"])
    usage.pop("seconds", None)
    return usage


def test_the_loop_in_the_box_makes_the_same_choices_as_in_the_process(tmp_path):
    """The model sees the same conversation, tools included, in both."""
    build, _ = SCENARIOS["approved_change"]
    local, boxed = make(tmp_path, "local"), make(tmp_path, "boxed")
    m1, m2 = build(local), build(boxed)
    run_task("t", m1, local.executor, local.registry, out=io.StringIO())
    run_boxed(boxed, m2, "t")

    def norm(msgs, e):
        return re.sub(r"call_\d+", "call_N", json.dumps(mask_all(e, msgs), sort_keys=True))

    assert [norm(m, local) for m in m1.seen] == [norm(m, boxed) for m in m2.seen]
    assert m1.tools_seen == m2.tools_seen


@pytest.mark.parametrize("boxed", [False, True], ids=["local", "boxed"])
def test_unicode_spaces_in_the_summary_become_plain_spaces(tmp_path, boxed):
    env = make(tmp_path, "env")
    llm = FakeLLM(reply(finish(summary="112.5\u202fGB free\u00a0on C:")))
    if boxed:
        r = run_boxed(env, llm, "t")
    else:
        r = run_task("t", llm, env.executor, env.registry, out=io.StringIO())
    assert r.summary == "112.5 GB free on C:"  # page, report, history and follow-up get this
    assert visible("a\u202fb") == "a\\u202fb"  # prompts and arguments still show the code


# --- a task that is stopped and resumed ------------------------------------------------------


def second_process(env):
    return Executor(
        env.registry,
        env.settings,
        env.audit,
        FakeApprover(),
        cancel=CancelToken(),
        agent_tools=agent_tool_names(env.registry, env.settings),
    )


def test_a_stopped_task_is_resumed_the_same_way_in_the_box_and_in_the_process(tmp_path):
    reports = []
    for name, boxed in (("local", False), ("boxed", True)):
        env = make(tmp_path, name)
        env.store = TaskStore(env.data)
        first = FakeLLM(
            reply(call("fs__make_dir", {"path": d(env, "new")})),
            reply(call("sys__info", {})),
            on_chat=lambda n, env=env: env.cancel.cancel() if n == 2 else None,
        )
        kw = {"store": env.store, "llm_url": URL, "llm_model": MODEL}
        if boxed:
            r1 = run_boxed(env, first, "organise", **kw)
        else:
            r1 = run_task("organise", first, env.executor, env.registry, out=io.StringIO(), **kw)
        assert r1.status == "cancelled" and r1.resumable and r1.task_id
        assert env.store.get(r1.task_id).state == "resumable"
        second = FakeLLM(reply(finish("done", "all set", [1])))
        ex = second_process(env)
        kw = {"llm_url": URL, "llm_model": MODEL}
        if boxed:
            r2 = resume_boxed(env, second, env.store, r1.task_id, executor=ex, **kw)
        else:
            r2 = resume_task(
                r1.task_id, second, ex, env.registry, env.store, out=io.StringIO(), **kw
            )
        assert r2.status == "done", r2
        masked = [re.sub(re.escape(r.task_id), "<id>", normal_report(env, r)) for r in (r1, r2)]
        reports.append((masked, audit_view(env)))
        assert env.store.get(r1.task_id) is None or env.store.get(r1.task_id).state != "running"
    assert reports[0][0] == reports[1][0]
    assert reports[0][1] == reports[1][1]


def test_resuming_an_unknown_task_says_so_before_a_box_is_started(tmp_path):
    from ghost.agent.errors import CannotResume

    env = make(tmp_path, "boxed")
    env.store = TaskStore(env.data)

    def spawn(task_id):
        raise AssertionError("no box should be started")

    from ghost.agent.host import resume_task_boxed

    with pytest.raises(CannotResume):
        resume_task_boxed(spawn, "deadbeef", FakeLLM(), env.executor, env.registry, env.store,
                          out=io.StringIO())  # fmt: skip


# --- the box holds nothing the host does not give it -----------------------------------------


def test_the_host_and_the_task_cli_path_never_import_the_loop_library():
    code = (
        "import sys, ghost.agent.host, ghost.agent.wire, ghost.agent.ending\n"
        "assert 'langgraph' not in sys.modules, "
        "[m for m in sys.modules if m.startswith('langgraph')][:3]\n"
    )
    done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr[-500:]


def test_the_box_loads_no_executor_policy_audit_log_or_desktop_code():
    code = (
        "import sys, ghost.box, ghost.agent.graph\n"
        "bad = [m for m in ('ghost.executor', 'ghost.security.policy',"
        " 'playwright', 'fastapi', 'uiautomation', 'mss', 'PIL')"
        " if m in sys.modules]\n"
        "assert not bad, bad\n"
    )
    done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr[-500:]


def test_the_boxs_environment_is_not_the_hosts(tmp_path, monkeypatch):
    """A plain subprocess inherits the environment; the real box is given none (tests/sandbox).
    What this checks: the box never needs a key to run a whole task."""
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    build, _ = SCENARIOS["found_and_done"]
    env = make(tmp_path, "boxed")
    assert run_boxed(env, build(env), "t").status == "done"


# --- the counts and the record survive the ways a task can end (A155, A159) -----------------------


def test_a_resume_after_a_double_ctrl_c_keeps_the_counts_of_the_first_stretch(tmp_path):
    """A155: the second Ctrl+C used to write a `task.end` row of zeros: the limits started over."""
    env = make(tmp_path, "boxed")
    env.store = TaskStore(env.data)
    env.executor.approver = _CtrlC()  # Ctrl+C at the prompt of the second call
    first = FakeLLM(
        reply(call("fs__list_dir", {"path": str(env.root)})),  # a read: no question
        reply(call("fs__make_dir", {"path": d(env, "new")})),  # the question: Ctrl+C
    )
    kw = {"store": env.store, "llm_url": URL, "llm_model": MODEL}
    r1 = run_boxed(env, first, "organise", **kw)
    assert r1.status == "cancelled" and r1.resumable and r1.model_calls == 2
    ends = [r for r in env.all_rows() if r["tool"] == "task.end"]
    assert json.loads(ends[-1]["args_json"])["model_calls"] == 2  # not zeros

    ex = second_process(env)
    r2 = resume_boxed(
        env, FakeLLM(reply(finish("failed", "stop here"))), env.store, r1.task_id,
        executor=ex, llm_url=URL, llm_model=MODEL,
    )  # fmt: skip
    assert r2.model_calls == 3 and r2.status == "failed"  # two carried over, one new


def test_a_kill_in_the_middle_of_an_action_does_not_repeat_it_after_a_resume(tmp_path):
    """A159: the box process dies while its call is running; the saved state is behind the audit
    log. The resume reads the log and reports the move: it is not done twice."""
    env = make(tmp_path, "boxed")
    env.store = TaskStore(env.data)
    (env.root / "m.txt").write_text("mine")
    move = call("fs__move", {"src": d(env, "m.txt"), "dst": d(env, "m2.txt")})
    made: list = []

    def spawn(task_id):
        process = plain_spawn(env.root.parent)(task_id)
        made.append(process)
        return process

    tool = env.registry.get("fs.move")
    real_run = tool.run

    def dies_then_moves(args, ctx):
        made[0].kill()  # the box is gone before the host can tell it anything
        made[0].wait(10)
        return real_run(args, ctx)

    object.__setattr__(tool, "run", dies_then_moves)
    try:
        kw = {"store": env.store, "llm_url": URL, "llm_model": MODEL}
        r1 = run_boxed(env, FakeLLM(reply(move)), "move it", spawn=spawn, **kw)
    finally:
        object.__setattr__(tool, "run", real_run)
    assert (env.root / "m2.txt").exists() and not (env.root / "m.txt").exists()
    assert r1.status == "unfinished" and r1.resumable, r1
    assert [(a.tool, a.status) for a in r1.actions] == [("fs.move", "ok")]  # from the audit row

    second = FakeLLM(reply(finish("done", "it was moved", [1])))
    r2 = resume_boxed(
        env, second, env.store, r1.task_id,
        executor=second_process(env), llm_url=URL, llm_model=MODEL,
    )  # fmt: skip
    assert r2.status == "done", r2
    moves = [r for r in env.all_rows() if r["tool"] == "fs.move"]
    assert [m["status"] for m in moves] == ["ok"]  # one row: the move was not asked or run again
    assert [(a.tool, a.status) for a in r2.actions] == [("fs.move", "ok")]


def test_a_resume_the_loop_cannot_do_is_a_refusal_with_the_reason_through_the_box(tmp_path):
    """The loop in the box raises `CannotResume` before it says `begin`: the host takes it as the
    first thing a resume may say, prints the reason escaped, and keeps the task."""
    from ghost.agent.errors import CannotResume

    env = make(tmp_path, "boxed")
    env.store = TaskStore(env.data)
    first = FakeLLM(
        reply(call("fs__make_dir", {"path": d(env, "new")})),
        reply(call("sys__info", {})),
        on_chat=lambda n: env.cancel.cancel() if n == 2 else None,
    )
    r1 = run_boxed(env, first, "organise", store=env.store, llm_url=URL, llm_model=MODEL)
    assert r1.resumable
    with pytest.raises(CannotResume, match="another-model"):
        resume_boxed(
            env, FakeLLM(), env.store, r1.task_id,
            executor=second_process(env), llm_url=URL, llm_model="another-model",
        )  # fmt: skip
    assert env.store.get(r1.task_id) is not None  # nothing was deleted
    assert (env.root / "new").is_dir() and len(
        [r for r in env.rows() if r["tool"] == "fs.make_dir"]
    ) == 1
