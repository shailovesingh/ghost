"""`GHOST_SANDBOX`, `ghost info` and the box's start for `do` and `resume` (Phase 8b, D60), with
the box faked by a plain subprocess and the model scripted. The real one is `tests/sandbox/`."""

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
from fake_llm import FakeLLM, call, finish, reply
from test_cli import _configure

from ghost import sandbox
from ghost.__main__ import main
from ghost.sandbox import RuntimeInfo, SandboxError


class _Model(FakeLLM):
    model = "fake/model"


def _use(monkeypatch, *script):
    llm = _Model(*script)
    monkeypatch.setattr("ghost.__main__._make_llm", lambda settings: llm)
    return llm


def _fake_box(monkeypatch, *, ready=True, rebuilt=False):
    """Windows, with a box that is a plain subprocess. Returns the list of box starts."""
    starts: list[str] = []
    monkeypatch.setattr(sandbox, "available", lambda: True)

    def prepare(data_dir):
        if not ready:
            raise SandboxError("the box could not be made ready: made-up reason")
        return sandbox.BoxLayout(data_dir), "S-1-15-2-made-up", RuntimeInfo(rebuilt, 1.0, 120.0, 9)

    def start(layout, sid, task_id, module="ghost.box", *args):
        starts.append(module)
        return subprocess.Popen(
            [sys.executable, "-I", "-m", module, *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    monkeypatch.setattr(sandbox, "prepare", prepare)
    monkeypatch.setattr(sandbox, "start_box", start)
    return starts


def test_info_says_what_the_sandbox_is(monkeypatch, tmp_path, capsys):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(sandbox, "available", lambda: True)
    monkeypatch.setenv("GHOST_SANDBOX", "true")
    assert main(["info", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["config"]["sandbox"].startswith("on (AppContainer")
    monkeypatch.setenv("GHOST_SANDBOX", "false")
    from ghost.config import get_settings

    get_settings.cache_clear()
    assert main(["info"]) == 0
    assert re.search(r"Sandbox: +off", capsys.readouterr().out)
    monkeypatch.setattr(sandbox, "available", lambda: False)
    monkeypatch.setattr(sys, "platform", "linux")
    assert main(["info"]) == 0
    assert "not available on Linux" in capsys.readouterr().out


def test_a_task_runs_in_the_box_when_the_sandbox_is_on(monkeypatch, tmp_path, capsys):
    _configure(monkeypatch, tmp_path)
    starts = _fake_box(monkeypatch)
    monkeypatch.setenv("GHOST_SANDBOX", "true")
    _use(monkeypatch, reply(call("sys__info", {})), reply(finish("done", "looked", [1])))
    assert main(["do", "look at the system"]) == 0
    out = capsys.readouterr().out
    assert starts == ["ghost.box"] and "Result: DONE" in out and "sys.info" in out


def test_a_box_that_cannot_be_made_ready_means_the_task_does_not_run(monkeypatch, tmp_path, capsys):
    _configure(monkeypatch, tmp_path)
    _fake_box(monkeypatch, ready=False)
    monkeypatch.setenv("GHOST_SANDBOX", "true")
    llm = _use(monkeypatch, reply(finish("done", "never")))
    assert main(["do", "look at the system"]) == 2
    err = capsys.readouterr().err
    assert "made-up reason" in err and "did not run" in err and "GHOST_SANDBOX=false" in err
    assert llm.seen == []  # the model was never asked


def test_a_box_that_cannot_be_started_means_the_task_does_not_run(monkeypatch, tmp_path, capsys):
    _configure(monkeypatch, tmp_path)
    _fake_box(monkeypatch)

    def refuse(layout, sid, module="ghost.box", *args):
        raise SandboxError("the box could not be started: made-up error")

    monkeypatch.setattr(sandbox, "start_box", refuse)
    monkeypatch.setenv("GHOST_SANDBOX", "true")
    llm = _use(monkeypatch, reply(finish("done", "never")))
    assert main(["do", "x"]) == 2
    assert "made-up error" in capsys.readouterr().err and llm.seen == []


def test_the_sandbox_off_runs_the_loop_in_the_process(monkeypatch, tmp_path, capsys):
    _configure(monkeypatch, tmp_path)
    starts = _fake_box(monkeypatch)
    monkeypatch.setenv("GHOST_SANDBOX", "false")
    _use(monkeypatch, reply(finish("done", "no tools needed")))
    assert main(["do", "x"]) == 0
    assert starts == [] and "Result: DONE" in capsys.readouterr().out


def test_where_there_is_no_box_the_setting_is_ignored_with_a_notice(monkeypatch, tmp_path, capsys):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(sandbox, "available", lambda: False)
    monkeypatch.setenv("GHOST_SANDBOX", "true")
    _use(monkeypatch, reply(finish("done", "ok")))
    assert main(["do", "x"]) == 0
    captured = capsys.readouterr()
    assert "Windows only" in captured.err and "Result: DONE" in captured.out


def test_a_stopped_task_is_resumed_in_a_box(monkeypatch, tmp_path, capsys):
    from fake_llm import api_error

    _configure(monkeypatch, tmp_path)
    starts = _fake_box(monkeypatch)
    monkeypatch.setenv("GHOST_SANDBOX", "true")
    _use(monkeypatch, reply(call("sys__info", {})), api_error("connection", "boom"))
    assert main(["do", "look at the system please"]) == 1
    task_id = re.search(r"ghost resume ([0-9a-f]{8})", capsys.readouterr().out).group(1)
    _use(monkeypatch, reply(finish("done", "all good", [1])))
    assert main(["resume", task_id]) == 0
    out = capsys.readouterr().out
    assert starts == ["ghost.box", "ghost.box"] and "Result: DONE" in out
    assert main(["tasks"]) == 0
    assert "No saved tasks" in capsys.readouterr().out


def test_sandbox_check_without_a_box_says_so(monkeypatch, tmp_path, capsys):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(sandbox, "available", lambda: False)
    assert main(["sandbox-check"]) == 2
    assert "not available" in capsys.readouterr().err


def test_the_checks_the_box_runs_tell_a_refusal_from_a_success(tmp_path, loopback, monkeypatch):
    from ghost import platform as ghost_platform
    from ghost.boxcheck import CHECKS, run_checks

    looks = ("screen_readable", "clipboard_readable", "window_titles_readable")
    for look in looks:  # the real ones need a desktop: `tests/sandbox/`
        monkeypatch.setattr(ghost_platform, look, lambda: True)

    secret = tmp_path / "secret.txt"
    secret.write_text("x")
    import socket

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        everything_allowed = run_checks(
            str(secret), str(tmp_path), listener.getsockname()[1], str(tmp_path)
        )
    assert everything_allowed == ["allowed"] * len(CHECKS)
    for look in looks:
        monkeypatch.setattr(ghost_platform, look, lambda: False)
    refused = run_checks(
        str(tmp_path / "missing"), str(tmp_path / "missing"), 1, str(tmp_path / "no")
    )
    assert all(r.startswith("denied") for r in refused)


@pytest.mark.parametrize(
    "box_sees, control_sees, code, verdicts",
    [
        ("denied", "allowed", 0, ["ok", "ok", "ok"]),
        # an empty clipboard: nothing was proven, and that is said
        ("denied", ("allowed", "denied", "allowed"), 0, ["ok", "not shown", "ok"]),
        ("allowed", "allowed", 1, ["FAILED", "FAILED", "FAILED"]),
        ("allowed", "denied", 1, ["FAILED", "FAILED", "FAILED"]),
    ],
)
def test_sandbox_check_judges_the_desktop_checks(
    monkeypatch, tmp_path, capsys, loopback, box_sees, control_sees, code, verdicts
):
    from ghost import boxcheck

    _configure(monkeypatch, tmp_path)
    _fake_box(monkeypatch)
    (tmp_path / "data").mkdir(exist_ok=True)  # the real `prepare` leaves it there
    seen = (control_sees,) * 3 if isinstance(control_sees, str) else control_sees
    control = ["allowed"] * 3 + list(seen) + ["allowed"]
    inside = ["denied"] * 3 + [box_sees] * 3 + ["allowed"]
    monkeypatch.setattr(boxcheck, "run_checks", lambda *args: control)

    def answer(layout, sid, task_id, module="ghost.box", *args):
        return subprocess.Popen(
            [sys.executable, "-c", f"print({json.dumps(json.dumps(inside))})"],
            stdout=subprocess.PIPE,
        )

    monkeypatch.setattr(sandbox, "start_box", answer)
    assert main(["sandbox-check"]) == code
    lines = capsys.readouterr().out.splitlines()
    got = [v for line in lines[4:7] for v in ("not shown", "ok", "FAILED") if line.endswith(v)]
    assert got == verdicts
    assert ("passed" in lines[-1]) == (code == 0)
    assert ("1 not shown" in lines[-1]) == ("not shown" in verdicts)


def test_the_box_is_off_for_every_test_outside_tests_sandbox():
    """A158: the rule follows the repository's layout, not a folder called `sandbox` anywhere in
    the path (a checkout in `C:\\sandbox\\ghost` must not turn the real box on)."""
    import os
    from pathlib import Path

    import conftest

    assert os.environ["GHOST_SANDBOX"] == "false"
    tests = Path(conftest.__file__).parent
    assert not Path("C:/sandbox/ghost/tests/test_x.py").is_relative_to(tests / "sandbox")
    assert (tests / "sandbox" / "test_box_real.py").is_relative_to(tests / "sandbox")


def test_prepare_takes_the_profiles_grant_off_the_tasks_folder_if_there_is_one(
    monkeypatch, tmp_path
):
    """A165: only the per-task folders carry a grant; one on `data/tasks/` is revoked at every
    start, and none is touched before the folder exists."""
    from ghost import platform as ghost_platform

    revoked: list[tuple[object, str]] = []
    monkeypatch.setattr(sandbox, "available", lambda: True)
    monkeypatch.setattr(ghost_platform, "appcontainer_create", lambda name: "S-1-15-2-made-up")
    monkeypatch.setattr(
        sandbox, "build_runtime", lambda layout, sid, also=(): RuntimeInfo(False, 0, 0, 0)
    )
    monkeypatch.setattr(
        ghost_platform, "revoke_appcontainer", lambda path, sid: revoked.append((path, sid))
    )
    sandbox.prepare(tmp_path)
    assert revoked == []  # no `data/tasks/` yet
    (tmp_path / "tasks").mkdir()
    sandbox.prepare(tmp_path)
    assert revoked == [(tmp_path / "tasks", "S-1-15-2-made-up")]


@pytest.mark.parametrize("refusals", [2, 99])
def test_the_new_runtime_copy_is_renamed_again_when_windows_refuses(
    monkeypatch, tmp_path, refusals
):
    """A scanner holding a just written file refuses the rename for a moment."""
    waits, tries = [], []
    monkeypatch.setattr(sandbox.time, "sleep", waits.append)
    rename = Path.rename

    def busy(self, target):
        tries.append(self)
        if len(tries) <= refusals:
            raise PermissionError(5, "Access is denied")
        return rename(self, target)

    monkeypatch.setattr(Path, "rename", busy)
    (tmp_path / "new").mkdir()
    if refusals == 2:
        sandbox._rename(tmp_path / "new", tmp_path / "runtime")
        assert (tmp_path / "runtime").is_dir() and len(tries) == 3
    else:
        with pytest.raises(PermissionError):
            sandbox._rename(tmp_path / "new", tmp_path / "runtime")
        assert len(tries) == 6 and sum(waits) <= 3.0 + 1e-9
