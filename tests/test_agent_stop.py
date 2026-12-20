"""Stop (Ctrl+C or the Stop key: both set the cancel flag) ends a task within 2 seconds while
Ghost waits for the model or for the owner (plan section 6)."""

import io
import threading
import time

import pytest
from conftest import make_env
from fake_llm import FakeLLM, call, reply

from ghost.agent.graph import run_task
from ghost.agent.messages import agent_tool_names
from ghost.security.approval import CliApprover

LIMIT_S = 2.0


@pytest.fixture
def aenv(tmp_path):
    env = make_env(tmp_path, desktop_apps=())
    env.executor.agent_tools = agent_tool_names(env.registry, env.settings)
    return env


class Hanging(FakeLLM):
    """A model request that does not come back until the test lets it."""

    def __init__(self, *script):
        super().__init__(*script)
        self.release = threading.Event()
        self.entered = threading.Event()

    def chat(self, messages, tools):
        self.entered.set()
        self.release.wait(30)
        return super().chat(messages, tools)


def stop_when(event, cancel, delay=0.2):
    def run():
        event.wait(5)
        time.sleep(delay)
        cancel.cancel()

    threading.Thread(target=run, daemon=True).start()


def test_stop_during_a_model_request_does_not_wait_for_the_answer(aenv):
    llm = Hanging(reply(call("sys__info", {})))
    stop_when(llm.entered, aenv.cancel)
    start = time.monotonic()
    r = run_task("t", llm, aenv.executor, aenv.registry, out=io.StringIO())
    took = time.monotonic() - start
    llm.release.set()
    assert took < LIMIT_S, took
    assert r.status == "cancelled" and r.resumable and aenv.rows() == []
    # the dropped request was sent, so it counts (as an estimate)
    assert r.model_calls == 1 and r.estimated_tokens > 0 and r.tokens == 0


def test_the_late_answer_of_a_dropped_request_is_not_used(aenv):
    llm = Hanging(reply(call("fs__make_dir", {"path": str(aenv.root / "late")})))
    stop_when(llm.entered, aenv.cancel)
    run_task("t", llm, aenv.executor, aenv.registry, out=io.StringIO())
    llm.release.set()
    time.sleep(0.3)
    assert not (aenv.root / "late").exists() and aenv.rows() == []


class _NeverAnswers:
    """stdin of a person who is away: `readline` blocks."""

    def __init__(self):
        self.release = threading.Event()

    def readline(self):
        self.release.wait(30)
        return ""


def test_stop_during_an_approval_prompt_ends_the_task_within_two_seconds(aenv):
    stdin = _NeverAnswers()
    entered = threading.Event()
    prompt = io.StringIO()

    class Writer(io.StringIO):
        def write(self, text):
            if "Approve" in text:
                entered.set()
            return super().write(text)

    approver = CliApprover(
        stdin=stdin, out=Writer(), is_tty=lambda: True, cancel=aenv.cancel, timeout=60
    )
    aenv.executor.approver = approver
    stop_when(entered, aenv.cancel)
    llm = FakeLLM(reply(call("fs__make_dir", {"path": str(aenv.root / "d")})))
    start = time.monotonic()
    r = run_task("t", llm, aenv.executor, aenv.registry, out=prompt)
    took = time.monotonic() - start
    stdin.release.set()
    assert took < LIMIT_S, took
    assert r.status == "cancelled" and r.resumable and not (aenv.root / "d").exists()
    # not "denied by you": nobody said no (A87)
    assert [(a.status, a.denied_by) for a in r.actions] == [("cancelled", None)]


def test_the_hotkey_callback_is_the_cancel_flag_and_the_banner_says_what_is_active(
    aenv, monkeypatch, capsys
):
    """What the CLI wires up: the Stop key calls `cancel.cancel`, like the first Ctrl+C."""
    from ghost.__main__ import _stop_key
    from ghost.platform import StopHotkey

    seen = {}

    def fake_register(on_press):
        seen["on_press"] = on_press
        key = StopHotkey()
        key.active = True
        key.close = lambda: seen.update(closed=True)
        return key

    monkeypatch.setattr("ghost.__main__.register_stop_hotkey", fake_register)
    with _stop_key(aenv.cancel):
        assert not aenv.cancel.cancelled
        seen["on_press"]()
        assert aenv.cancel.cancelled
    assert seen["closed"] is True  # released when the task ends
    assert "Ctrl+Alt+End" in capsys.readouterr().err


def test_when_the_key_is_taken_the_banner_says_so_and_ctrl_c_still_works(aenv, monkeypatch, capsys):
    from ghost.__main__ import _stop_key
    from ghost.platform import StopHotkey

    def taken(on_press):
        key = StopHotkey()
        key.note = "Ctrl+Alt+End is already used by another program"
        return key

    monkeypatch.setattr("ghost.__main__.register_stop_hotkey", taken)
    with _stop_key(aenv.cancel):
        pass
    err = capsys.readouterr().err
    assert "not active" in err and "already used by another program" in err
    assert "Ctrl+C still works" in err
