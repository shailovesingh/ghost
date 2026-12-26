"""The executor: one audit row per call, fail-closed auditing, approval binding, cancellation."""

import io
import json
import os
import sys
import threading

import pytest
from conftest import FakeApprover, make_env

from ghost.config import Settings
from ghost.executor import Executor
from ghost.security.approval import CliApprover
from ghost.security.paths import PathDenied, PathNotFound
from ghost.tools import filesystem as fs_mod
from ghost.tools.base import (
    FsPath,
    Interrupted,
    RiskTier,
    Tool,
    ToolArgs,
    ToolError,
    ToolRegistry,
)


def statuses(env):
    return [r["status"] for r in env.rows()]


def test_one_row_per_outcome(env):
    (env.root / "a.txt").write_text("x")
    env.run("fs.list_dir", {"path": str(env.root)})  # ok
    env.run("fs.read_text", {"path": str(env.root / "missing.txt")})  # error
    env.run("fs.list_dir", {"path": str(env.outside)})  # denied by policy
    env.run("fs.list_dir", {"path": str(env.root), "bogus": 1})  # invalid
    env.run("no.such_tool", {})  # denied (unknown)
    env.approver.approve = False
    env.run("fs.make_dir", {"path": str(env.root / "d1")})  # denied by the user
    env.approver.approve, env.approver.hash_override = True, "0" * 64
    env.run("fs.make_dir", {"path": str(env.root / "d2")})  # denied: hash mismatch
    env.approver.hash_override = None
    env.cancel.cancel()
    env.run("fs.make_dir", {"path": str(env.root / "d3")})  # cancelled
    assert statuses(env) == [
        "ok",
        "error",
        "denied",
        "invalid",
        "denied",
        "denied",
        "denied",
        "cancelled",
    ]
    assert len({r["id"] for r in env.rows()}) == 8
    assert not (env.root / "d1").exists() and not (env.root / "d2").exists()
    assert not (env.root / "d3").exists()


def test_successful_mutation_has_a_single_finished_row(env):
    obs = env.run("fs.make_dir", {"path": str(env.root / "new")})
    assert obs.ok and obs.verified is True and obs.status == "ok"
    (row,) = env.rows()
    assert row["id"] == obs.audit_id
    assert (row["status"], row["decision"], row["approved"], row["verified"], row["risk"]) == (
        "ok",
        "ask",
        1,
        1,
        2,
    )
    assert row["ops_hash"] == env.approver.requests[0].ops_hash and row["caller"] == "test"


def test_audit_failure_means_the_mutation_does_not_run(env, monkeypatch):
    def boom(**_):
        raise OSError("disk full")

    monkeypatch.setattr(env.audit, "record", boom)
    obs = env.run("fs.make_dir", {"path": str(env.root / "new")})
    assert not obs.ok and "audit" in obs.error
    assert not (env.root / "new").exists()


def test_approval_for_a_different_hash_is_a_deny(env):
    (env.root / "a.txt").write_text("x")
    env.approver.hash_override = "f" * 64
    obs = env.run("fs.move", {"src": str(env.root / "a.txt"), "dst": str(env.root / "b.txt")})
    assert obs.status == "denied" and "does not match" in obs.error
    assert (env.root / "a.txt").exists() and not (env.root / "b.txt").exists()


def test_operation_changing_after_approval_is_a_deny(tmp_path):
    """The ops are recomputed just before running; any difference voids the approval."""
    calls = []

    def describe(args, paths):
        calls.append(1)
        return [f"call {len(calls)}"]  # differs between the prompt and the recheck

    class Args(ToolArgs):
        path: FsPath.write_new

    ran = []
    registry = ToolRegistry()
    registry.register(
        Tool(
            "t.mut",
            "d",
            Args,
            RiskTier.R2,
            lambda a, c: ran.append(1) or {},
            lambda *a: None,
            describe,
        )
    )
    env = make_env(tmp_path, registry)
    obs = env.run("t.mut", {"path": str(env.root / "x")})
    assert obs.status == "denied" and "changed while" in obs.error and not ran


@pytest.mark.skipif(sys.platform != "win32", reason="needs junctions")
def test_junction_retargeted_during_approval_is_a_deny(env):
    import _winapi

    for d in ("one", "two"):
        (env.root / d).mkdir()
        (env.root / d / "a.txt").write_text(d)
    link = env.root / "link"
    _winapi.CreateJunction(str(env.root / "one"), str(link))
    real_ask = env.approver.ask

    def ask_then_retarget(request):
        result = real_ask(request)
        os.rmdir(link)  # removes the junction only, not its target
        _winapi.CreateJunction(str(env.root / "two"), str(link))
        return result

    env.approver.ask = ask_then_retarget
    obs = env.run("fs.move", {"src": str(link / "a.txt"), "dst": str(env.root / "moved.txt")})
    assert obs.status == "denied" and "changed while" in obs.error
    assert (env.root / "one" / "a.txt").exists() and (env.root / "two" / "a.txt").exists()


def test_tool_sees_a_changed_path_as_denied(env):
    ctx = env.ctx(decided={"src": str(env.root / "elsewhere")})
    with pytest.raises(Exception, match="changed since it was approved"):
        ctx.resolve(str(env.root / "a.txt"), loc="src")


def test_cli_approver_timeout_is_a_deny(env):
    (env.root / "a.txt").write_text("x")
    release = threading.Event()

    class Blocking(io.StringIO):
        def readline(self, *a):
            release.wait(5)
            return ""

    slow = CliApprover(stdin=Blocking(), out=io.StringIO(), is_tty=lambda: True, timeout=0.2)
    env.executor.approver = slow
    try:
        obs = env.run("fs.move", {"src": str(env.root / "a.txt"), "dst": str(env.root / "b.txt")})
    finally:
        release.set()
    assert obs.status == "denied" and "timed out" in obs.error
    assert (env.root / "a.txt").exists()


def test_approver_crash_is_a_deny(env):
    def crash(request):
        raise RuntimeError("terminal exploded")

    env.executor.approver.ask = crash
    obs = env.run("fs.make_dir", {"path": str(env.root / "d")})
    assert obs.status == "denied" and not (env.root / "d").exists()


@pytest.mark.parametrize(
    "raw",
    [
        '{"path": "x", "extra": 1}',  # unknown field
        '{"path": 5}',  # wrong type (strict)
        '{"path": "x", "limit": "5"}',  # numeric string is not an int
        '{"path": "x", "limit": 0}',  # out of range
        "{}",  # missing
        "not json",
        "[1, 2]",
    ],
)
def test_invalid_arguments_return_an_observation(env, raw):
    obs = env.executor.execute("fs.list_dir", raw, caller="test")
    assert not obs.ok and obs.status == "invalid" and obs.error.startswith("invalid arguments")
    assert env.rows()[-1]["status"] == "invalid"


def test_non_dict_python_args_are_invalid_not_an_exception(env):
    assert env.executor.execute("fs.list_dir", ["x"], caller="test").status == "invalid"  # type: ignore[arg-type]


def test_args_are_redacted_and_capped_in_the_audit_log(env):
    token = "gsk_" + "a1B2c3D4" * 3
    env.executor.execute(
        "fs.list_dir", json.dumps({"path": token, "x": "y" * 10_000}), caller="test"
    )
    args = env.rows()[-1]["args_json"]
    assert token not in args and len(args) < 4200 and args.endswith("[truncated]")


def test_batch_cancelled_midway_reports_done_and_skipped(env, monkeypatch):
    for n in "abc":
        (env.root / f"{n}.txt").write_text(n)
    real = fs_mod._do_move

    def move_then_cancel(*a, **k):
        result = real(*a, **k)
        env.cancel.cancel()
        return result

    monkeypatch.setattr(fs_mod, "_do_move", move_then_cancel)
    moves = [{"src": str(env.root / f"{n}.txt"), "dst": str(env.root / f"{n}2.txt")} for n in "abc"]
    obs = env.run("fs.move_batch", {"moves": moves})
    assert obs.status == "cancelled" and not obs.ok and obs.error == "cancelled"
    assert len(obs.data["done"]) == 1 and len(obs.data["skipped"]) == 2
    assert obs.verified is True  # what was done is verified
    assert (env.root / "a2.txt").exists() and (env.root / "b.txt").exists()
    assert statuses(env) == ["cancelled"]


def test_deadline_stops_a_batch(tmp_path):
    env = make_env(tmp_path, timeout_s=-1)
    (env.root / "a.txt").write_text("a")
    obs = env.run(
        "fs.move_batch",
        {"moves": [{"src": str(env.root / "a.txt"), "dst": str(env.root / "b.txt")}]},
    )
    assert obs.status == "cancelled" and obs.error == "timeout"
    assert obs.data["done"] == [] and len(obs.data["skipped"]) == 1
    assert (env.root / "a.txt").exists()


def test_failed_verification_is_not_ok(env, monkeypatch):
    (env.root / "a.txt").write_text("x")
    real_rename = fs_mod.os.rename

    def rename_and_leave_a_copy(s, d):  # moves, but the source name is taken again
        real_rename(s, d)
        with open(s, "w") as f:
            f.write("x")

    monkeypatch.setattr(fs_mod.os, "rename", rename_and_leave_a_copy)
    obs = env.run("fs.move", {"src": str(env.root / "a.txt"), "dst": str(env.root / "b.txt")})
    assert not obs.ok and obs.verified is False and "verification failed" in obs.error
    assert env.rows()[-1]["verified"] == 0


def _custom_env(tmp_path, run, risk=RiskTier.R0):
    class Args(ToolArgs):
        path: FsPath.read

    extra = {"verify": lambda *a: None, "describe": lambda *a: ["x"]} if risk >= RiskTier.R2 else {}
    registry = ToolRegistry()
    registry.register(Tool("t.custom", "d", Args, risk, run, **extra))
    env = make_env(tmp_path, registry)
    return env, {"path": str(env.root)}


def test_a_crashing_tool_never_raises(tmp_path):
    def run(args, ctx):
        raise RuntimeError("kaboom")

    env, args = _custom_env(tmp_path, run)
    obs = env.run("t.custom", args)
    assert obs.status == "error" and "kaboom" in obs.error
    assert statuses(env) == ["error"]


def test_tool_error_carries_partial_data(tmp_path):
    def run(args, ctx):
        raise ToolError("half done", {"n": 1})

    env, args = _custom_env(tmp_path, run)
    obs = env.run("t.custom", args)
    assert obs.status == "error" and obs.error == "half done" and obs.data == {"n": 1}


def test_interrupt_carries_partial_data(tmp_path):
    def run(args, ctx):
        raise Interrupted("cancelled", {"n": 2})

    env, args = _custom_env(tmp_path, run)
    obs = env.run("t.custom", args)
    assert obs.status == "cancelled" and obs.data == {"n": 2}


def test_r4_tool_is_denied_and_not_run(tmp_path):
    ran = []
    env, args = _custom_env(tmp_path, lambda a, c: ran.append(1) or {}, RiskTier.R4)
    obs = env.run("t.custom", args)
    assert obs.status == "denied" and not ran


def test_crashing_verify_is_a_failed_verification(tmp_path):
    class Args(ToolArgs):
        path: FsPath.write_new

    def bad_verify(*a):
        raise RuntimeError("oops")

    registry = ToolRegistry()
    registry.register(
        Tool("t.mut", "d", Args, RiskTier.R2, lambda a, c: {}, bad_verify, lambda a, p: ["x"])
    )
    env = make_env(tmp_path, registry)
    obs = env.run("t.mut", {"path": str(env.root / "x")})
    assert not obs.ok and obs.verified is False


@pytest.mark.parametrize(("answer", "moved"), [("y\n", True), ("n\n", False), ("", False)])
def test_end_to_end_with_the_real_cli_approver(env, answer, moved):
    (env.root / "a.txt").write_text("x")
    env.executor.approver = CliApprover(
        stdin=io.StringIO(answer), out=io.StringIO(), is_tty=lambda: True
    )
    obs = env.run("fs.move", {"src": str(env.root / "a.txt"), "dst": str(env.root / "b.txt")})
    assert obs.ok is moved and (env.root / "b.txt").exists() is moved


# --- review round 1 -----------------------------------------------------------------------


def _executor_with_data_inside_root(tmp_path):
    from ghost.config import Settings
    from ghost.executor import Executor
    from ghost.storage import AuditLog
    from ghost.tools import default_registry

    root = (tmp_path / "root").resolve()
    (root / "work").mkdir(parents=True)
    settings = Settings(allowed_roots=[root], data_dir=root / "work" / "data")
    audit = AuditLog(settings.data_dir / "ghost.db")
    approver = FakeApprover()
    return Executor(default_registry(), settings, audit, approver), approver, root, audit


def test_moving_a_folder_above_the_audit_db_is_denied_and_nothing_is_asked(tmp_path):
    ex, approver, root, audit = _executor_with_data_inside_root(tmp_path)
    obs = ex.execute(
        "fs.move", {"src": str(root / "work"), "dst": str(root / "work2")}, caller="test"
    )
    assert obs.status == "denied" and "contains a protected location" in obs.error
    assert approver.requests == [] and (root / "work" / "data" / "ghost.db").exists()
    assert audit.latest(1)[0]["status"] == "denied"  # and the trail is still being written


def test_moving_credential_ancestors_through_the_executor_is_denied(env, monkeypatch):
    for var, rel in [
        ("HOME", "home"),
        ("USERPROFILE", "home"),
        ("APPDATA", "home/AppData/Roaming"),
        ("LOCALAPPDATA", "home/AppData/Local"),
    ]:
        monkeypatch.setenv(var, str(env.root / rel))
    state = env.root / "home/AppData/Local/Google/Chrome/User Data"
    state.mkdir(parents=True)
    (state / "Local State").write_text("secret")
    (env.root / "home/.config/gh").mkdir(parents=True)
    (env.root / "home/.config/gh/hosts.yml").write_text("oauth_token: x")
    for src in ("home/AppData/Local/Google", "home/.config"):
        obs = env.run("fs.move", {"src": str(env.root / src), "dst": str(env.root / "moved")})
        assert obs.status == "denied", src
    assert env.approver.requests == []
    assert (state / "Local State").exists()
    read = env.run("fs.read_text", {"path": str(state / "Local State")})
    assert read.status == "denied"


def test_control_characters_in_a_batch_are_denied_before_any_prompt(env):
    """Review A2: a hidden terminal escape must never reach the approval prompt."""
    (env.root / "important").write_text("x")
    spoof = str(env.root / "zz") + "\x1b[1A\x1b[2K\r  move C:\\a -> C:\\b"
    moves = [
        {"src": str(env.root / "important"), "dst": str(env.root / "gone")},
        {"src": str(env.root / "important2"), "dst": spoof},
    ]
    obs = env.run("fs.move_batch", {"moves": moves})
    assert obs.status == "denied" and "moves[1].dst" in obs.error
    assert env.approver.requests == [] and (env.root / "important").exists()


@pytest.mark.parametrize("risk", [RiskTier.R0, RiskTier.R2])
def test_keyboard_interrupt_still_finishes_the_audit_row(tmp_path, risk):
    def run(args, ctx):
        raise KeyboardInterrupt

    env, args = _custom_env(tmp_path, run, risk)
    with pytest.raises(KeyboardInterrupt):
        env.run("t.custom", args)
    (row,) = env.rows()
    assert row["status"] == "cancelled" and row["error"] == "interrupted"


@pytest.mark.parametrize(
    ("exc", "status"),
    [
        (PathDenied("path changed since it was approved"), "denied"),
        (PathNotFound("path does not exist"), "error"),
    ],
)
def test_path_exceptions_inside_a_tool_are_classified_and_audited_once(tmp_path, exc, status):
    def run(args, ctx):
        raise exc

    env, args = _custom_env(tmp_path, run)
    obs = env.run("t.custom", args)
    assert obs.status == status and obs.error.endswith(exc.reason)
    assert statuses(env) == [status]


def test_missing_path_inside_a_tool_is_an_error_not_a_denial(env):
    obs = env.run("fs.read_text", {"path": str(env.root / "nope.txt")})
    assert obs.status == "error" and obs.error == "path does not exist"


def test_batch_path_denial_keeps_the_partial_report_and_is_denied(env, monkeypatch):
    for n in "ab":
        (env.root / f"{n}.txt").write_text(n)
    real = fs_mod._do_move
    calls = []

    def second_item_changes(src, dst, ctx, src_loc, dst_loc, *kept):
        calls.append(src_loc)
        if len(calls) == 2:
            raise PathDenied("path changed since it was approved")
        return real(src, dst, ctx, src_loc, dst_loc, *kept)

    monkeypatch.setattr(fs_mod, "_do_move", second_item_changes)
    moves = [{"src": str(env.root / f"{n}.txt"), "dst": str(env.root / f"{n}2.txt")} for n in "ab"]
    obs = env.run("fs.move_batch", {"moves": moves})
    assert obs.status == "denied" and len(obs.data["done"]) == 1
    assert obs.data["failed"][0]["index"] == 1 and obs.verified is True
    assert statuses(env) == ["denied"]


def test_verifier_crash_after_a_failed_batch_is_unverified(env, monkeypatch):
    (env.root / "a.txt").write_text("a")
    (env.root / "b.txt").write_text("b")
    (env.root / "a2.txt").write_text("in the way")

    def crash(*a):
        raise RuntimeError("verifier bug")

    tool = env.registry.get("fs.move_batch")
    env.registry._tools["fs.move_batch"] = Tool(
        tool.name, tool.description, tool.args_model, tool.risk, tool.run, crash, tool.describe
    )
    moves = [
        {"src": str(env.root / "b.txt"), "dst": str(env.root / "b2.txt")},
        {"src": str(env.root / "a.txt"), "dst": str(env.root / "a2.txt")},
    ]
    obs = env.run("fs.move_batch", {"moves": moves})
    assert obs.status == "error" and obs.verified is False
    assert env.rows()[-1]["verified"] == 0


def test_unserialisable_python_args_do_not_escape(env):
    circular: dict = {}
    circular["self"] = circular
    obs = env.executor.execute("fs.list_dir", circular, caller="test")
    assert obs.status == "invalid" and len(env.rows()) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="needs junctions")
def test_junction_retargeted_between_batch_items_is_denied(env, monkeypatch):
    """The per-item TOCTOU guard: item 1's path no longer matches what was approved."""
    import _winapi

    for d in ("one", "two"):
        (env.root / d).mkdir()
        (env.root / d / "b.txt").write_text(d)
    for n in ("a", "c"):
        (env.root / f"{n}.txt").write_text(n)
    link = env.root / "link"
    _winapi.CreateJunction(str(env.root / "one"), str(link))
    real = fs_mod._do_move

    def move_then_retarget(src, dst, ctx, src_loc, dst_loc, *kept):
        result = real(src, dst, ctx, src_loc, dst_loc, *kept)
        if src_loc == "moves[0].src":
            os.rmdir(link)  # removes the junction only
            _winapi.CreateJunction(str(env.root / "two"), str(link))
        return result

    monkeypatch.setattr(fs_mod, "_do_move", move_then_retarget)
    moves = [
        {"src": str(env.root / "a.txt"), "dst": str(env.root / "a2.txt")},
        {"src": str(link / "b.txt"), "dst": str(env.root / "moved.txt")},
        {"src": str(env.root / "c.txt"), "dst": str(env.root / "c2.txt")},
    ]
    obs = env.run("fs.move_batch", {"moves": moves})
    assert obs.status == "denied" and "path changed since it was approved" in obs.error
    assert len(obs.data["done"]) == 1 and obs.data["failed"][0]["index"] == 1
    assert len(obs.data["skipped"]) == 1 and obs.verified is True
    assert (env.root / "a2.txt").exists() and (env.root / "c.txt").exists()
    assert (env.root / "one" / "b.txt").exists() and (env.root / "two" / "b.txt").exists()
    assert not (env.root / "moved.txt").exists()
    assert statuses(env) == ["denied"]


# --- Phase 3: who refused, and reads asked for the agent --------------------------------------


def agent_env(tmp_path, **kw):
    env = make_env(tmp_path, **kw)
    env.executor.agent_tools = frozenset({"fs.read_text", "fs.list_dir", "fs.make_dir"})
    return env


def test_denied_by_says_who_refused(env):
    from ghost.security.approval import ApprovalResult

    outside = env.run("fs.list_dir", {"path": str(env.outside)})
    assert outside.denied_by == "policy"
    env.approver.approve = False
    assert env.run("fs.make_dir", {"path": str(env.root / "a")}).denied_by == "user"
    env.approver.approve, env.approver.hash_override = True, "0" * 64
    assert env.run("fs.make_dir", {"path": str(env.root / "b")}).denied_by == "policy"
    env.approver.hash_override = None

    class Away:
        def ask(self, request):
            return ApprovalResult(False, request.ops_hash, "timed out", unattended=True)

    env.executor.approver = Away()
    assert env.run("fs.make_dir", {"path": str(env.root / "c")}).denied_by == "timeout"

    class Broken:
        def ask(self, request):
            raise RuntimeError("boom")

    env.executor.approver = Broken()
    assert env.run("fs.make_dir", {"path": str(env.root / "d")}).denied_by == "policy"
    ok = env.run("fs.list_dir", {"path": str(env.root)})
    invalid = env.run("fs.list_dir", {"path": 3})
    assert ok.denied_by is None and invalid.denied_by is None and invalid.status == "invalid"


def test_a_denial_found_inside_a_tool_is_a_policy_denial(tmp_path):
    class A(ToolArgs):
        path: FsPath.read

    def run(args, ctx):
        raise ToolError("changed", denied=True)

    registry = ToolRegistry()
    registry.register(Tool("t.denies", "d", A, RiskTier.R0, run))
    env = make_env(tmp_path, registry)
    obs = env.run("t.denies", {"path": str(env.root)})
    assert obs.status == "denied" and obs.denied_by == "policy"


def test_an_agent_read_is_asked_with_the_provider_host_and_audited_before_it_runs(tmp_path):
    env = agent_env(tmp_path)
    (env.root / "a.txt").write_text("hello")
    seen = []
    real = env.audit.record
    env.audit.record = lambda **kw: (seen.append(kw.get("status")), real(**kw))[1]
    obs = env.executor.execute("fs.read_text", {"path": str(env.root / "a.txt")}, caller="agent")
    assert obs.ok and obs.data["text"] == "hello"
    (request,) = env.approver.requests
    assert request.source == "the AI agent"
    assert request.ops[0].startswith("read up to 65536 bytes of text from ")
    assert request.ops[-1] == "the content read will be sent to api.groq.com (the LLM provider)"
    assert seen == ["started"]  # the row was written before the read, then updated
    (row,) = env.rows()
    assert row["caller"] == "agent" and row["approved"] == 1 and row["status"] == "ok"


def test_an_agent_read_that_is_not_approved_returns_nothing_and_is_audited(tmp_path):
    env = agent_env(tmp_path)
    (env.root / "a.txt").write_text("hello")
    env.approver.approve = False
    obs = env.executor.execute("fs.read_text", {"path": str(env.root / "a.txt")}, caller="agent")
    assert obs.status == "denied" and obs.denied_by == "user" and "hello" not in str(obs)
    (row,) = env.rows()
    assert row["status"] == "denied" and row["approved"] == 0


def test_a_person_reading_is_not_asked_but_the_agent_listing_names_is_not_either(tmp_path):
    env = agent_env(tmp_path)
    (env.root / "a.txt").write_text("hello")
    assert env.executor.execute("fs.read_text", {"path": str(env.root / "a.txt")}, caller="cli").ok
    assert env.executor.execute("fs.list_dir", {"path": str(env.root)}, caller="agent").ok
    assert not env.approver.requests


def test_the_prompt_names_a_local_endpoint_with_its_port(tmp_path):
    env = agent_env(tmp_path)
    settings = Settings(
        allowed_roots=[env.root], data_dir=env.data, llm_base_url="http://localhost:11434/v1"
    )
    executor = Executor(
        env.registry,
        settings,
        env.audit,
        env.approver,
        agent_tools=frozenset({"fs.read_text"}),
    )
    (env.root / "a.txt").write_text("x")
    executor.execute("fs.read_text", {"path": str(env.root / "a.txt")}, caller="agent")
    assert env.approver.requests[0].ops[-1].endswith("sent to localhost:11434 (the LLM provider)")


# --- review round 1 (A19) ------------------------------------------------------------------


def test_text_with_a_lone_surrogate_still_gets_its_audit_row(env):
    """The surrogate cannot be stored as UTF-8; it is written out, and the call keeps its row."""
    a = env.executor.execute("fs.\ud800x", "{}", caller="agent")
    b = env.executor.execute("fs.\ud801x", "{}", caller="agent")
    raw = '{"root": "' + str(env.root) + '", "pattern": "\ud800"}'
    c = env.executor.execute("fs.find_files", raw, caller="agent")
    assert a.audit_id and b.audit_id and c.audit_id
    rows = {r["id"]: r for r in env.audit.latest(10)}
    assert rows[a.audit_id]["tool"] == "fs.\\ud800x" and rows[b.audit_id]["tool"] == "fs.\\ud801x"
    assert "\\ud800" in rows[c.audit_id]["args_json"]
