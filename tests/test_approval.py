import io
import threading

import pytest

from ghost.executor import CancelToken
from ghost.security.approval import CliApprover, make_request, ops_hash
from ghost.tools.base import RiskTier


def request(*ops):
    return make_request("fs.move", RiskTier.R2, ops or ("move a -> b", "move c -> d"))


def approver(text, *, tty=True, **kw):
    out = io.StringIO()
    return CliApprover(stdin=io.StringIO(text), out=out, is_tty=lambda: tty, **kw), out


@pytest.mark.parametrize("answer", ["y\n", "Y\n", "yes\n", "  YES  \n"])
def test_yes_approves_with_the_requests_hash(answer):
    a, _ = approver(answer)
    r = request()
    result = a.ask(r)
    assert result.approved and result.ops_hash == r.ops_hash


@pytest.mark.parametrize("answer", ["n\n", "\n", "yep\n", "ok\n", "y n\n"])
def test_anything_else_denies(answer):
    assert not approver(answer)[0].ask(request()).approved


def test_eof_denies():
    a, _ = approver("")
    result = a.ask(request())
    assert not result.approved and "end of file" in result.reason


def test_non_tty_denies_even_with_a_yes_waiting():
    a, out = approver("y\n", tty=False)
    result = a.ask(request())
    assert not result.approved and "terminal" in result.reason
    assert "Approve?" not in out.getvalue()


def test_prompt_shows_every_op():
    a, out = approver("n\n")
    a.ask(request("move a -> b", "move c -> d", "move e -> f"))
    text = out.getvalue()
    assert all(op in text for op in ("a -> b", "c -> d", "e -> f")) and "R2" in text


def test_timeout_denies():
    release = threading.Event()

    class Blocking(io.StringIO):
        def readline(self, *a):
            release.wait(5)
            return ""

    a = CliApprover(stdin=Blocking(), out=io.StringIO(), is_tty=lambda: True, timeout=0.3)
    try:
        result = a.ask(request())
    finally:
        release.set()
    assert not result.approved and result.reason == "timed out"


def test_cancel_denies():
    release = threading.Event()
    cancel = CancelToken()
    cancel.cancel()

    class Blocking(io.StringIO):
        def readline(self, *a):
            release.wait(5)
            return ""

    a = CliApprover(stdin=Blocking(), out=io.StringIO(), is_tty=lambda: True, cancel=cancel)
    try:
        assert a.ask(request()).reason == "cancelled"
    finally:
        release.set()


def test_ops_hash_binds_tool_content_and_order():
    base = ops_hash("fs.move", ["a", "b"])
    assert base == ops_hash("fs.move", ["a", "b"])
    assert base != ops_hash("fs.move", ["b", "a"])
    assert base != ops_hash("fs.move", ["a", "b", "c"])
    assert base != ops_hash("fs.move_batch", ["a", "b"])


def test_prompt_escapes_terminal_control_and_bidi_characters():
    evil = "move a -> b\x1b[1A\x1b[2K\r  move x -> y\u202e\n\x85"
    a, out = approver("n\n")
    a.ask(request(evil))
    text = out.getvalue()
    for raw in ("\x1b", "\r", "\u202e", "\x85"):
        assert raw not in text
    assert "\\x1b[1A" in text and "\\r" in text and "\\u202e" in text
    # the whole hostile op stays on one visible line
    (line,) = [ln for ln in text.splitlines() if "move a -> b" in ln]
    assert "move x -> y" in line


def test_printable_keeps_normal_text():
    from ghost.security.approval import printable

    assert printable("move C:\\a b\\résumé.txt -> D") == "move C:\\a b\\résumé.txt -> D"


# --- the console check (Phase 1b carry-over) -------------------------------------------------


def test_default_check_is_the_platform_console_check(monkeypatch):
    """Without an injected check, a stdin that is not a real console denies before any prompt."""
    monkeypatch.setattr("ghost.security.approval.stdin_is_console", lambda: False)
    out = io.StringIO()
    result = CliApprover(stdin=io.StringIO("y\n"), out=out).ask(request())
    assert not result.approved and "terminal" in result.reason
    assert "Approve?" not in out.getvalue()
    monkeypatch.setattr("ghost.security.approval.stdin_is_console", lambda: True)
    assert CliApprover(stdin=io.StringIO("y\n"), out=io.StringIO()).ask(request()).approved


def test_nul_and_pipes_are_not_a_console():
    """On Windows `isatty()` is True for NUL; the real console check must not be fooled."""
    import subprocess
    import sys

    code = (
        "import sys; from ghost.platform import stdin_is_console;"
        " print(stdin_is_console(), file=sys.stderr)"
    )
    for stdin in (subprocess.DEVNULL, subprocess.PIPE):
        done = subprocess.run(
            [sys.executable, "-c", code], stdin=stdin, capture_output=True, text=True
        )
        assert done.stderr.strip() == "False", (stdin, done.stderr)


def test_approving_through_the_real_approver_with_nul_stdin_is_denied(tmp_path):
    import subprocess
    import sys

    code = (
        "import io, sys\n"
        "from ghost.security.approval import CliApprover, make_request\n"
        "from ghost.tools.base import RiskTier\n"
        "request = make_request('fs.move', RiskTier.R2, ['move a -> b'])\n"
        "r = CliApprover(out=io.StringIO()).ask(request)\n"
        "print(r.approved, r.reason, file=sys.stderr)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], stdin=subprocess.DEVNULL, capture_output=True, text=True
    )
    assert done.stderr.strip().startswith("False stdin is not a terminal"), done.stderr


# --- Phase 3: type-ahead, unattended answers, who asked -------------------------------------


class TypeAhead:
    """A console with keystrokes already waiting. `flush` throws them away; the person then
    types `answer` once the prompt is on screen."""

    def __init__(self, waiting: str, answer: str, out: io.StringIO):
        self.waiting, self.answer, self.out = waiting, answer, out
        self.flushed_after_prompt = None

    def flush(self):
        self.flushed_after_prompt = "[y/N]" in self.out.getvalue()
        self.waiting = ""

    def readline(self):
        return self.waiting or self.answer


def test_typed_ahead_input_is_discarded_after_the_prompt_is_shown():
    out = io.StringIO()
    console = TypeAhead(waiting="y\n", answer="n\n", out=out)  # "y" typed before the prompt
    a = CliApprover(stdin=console, out=out, is_tty=lambda: True, flush=console.flush)
    result = a.ask(request())
    assert not result.approved and console.flushed_after_prompt is True


def test_without_the_flush_the_early_y_would_have_approved():
    """The control for the test above: this is exactly what the flush prevents."""
    out = io.StringIO()
    console = TypeAhead(waiting="y\n", answer="n\n", out=out)
    a = CliApprover(stdin=console, out=out, is_tty=lambda: True, flush=lambda: None)
    assert a.ask(request()).approved


def test_a_flush_that_fails_denies_and_nothing_is_read():
    def broken():
        raise OSError("no console")

    class MustNotRead(io.StringIO):
        def readline(self, *a):
            raise AssertionError("read after a failed flush")

    a = CliApprover(stdin=MustNotRead(), out=io.StringIO(), is_tty=lambda: True, flush=broken)
    result = a.ask(request())
    assert not result.approved and result.unattended and "keystrokes" in result.reason


def test_with_a_test_stdin_the_default_flush_touches_no_real_console(monkeypatch):
    called = []
    monkeypatch.setattr("ghost.security.approval.flush_console_input", lambda: called.append(1))
    assert approver("y\n")[0].ask(request()).approved and not called
    CliApprover(is_tty=lambda: True)  # real stdin: the platform flush is the default
    assert CliApprover(is_tty=lambda: True)._flush is not None


@pytest.mark.parametrize(
    ("kind", "unattended"),
    [("eof", True), ("no", False), ("yes", False), ("not_a_tty", True), ("timeout", True)],
)
def test_only_unanswered_prompts_are_marked_unattended(kind, unattended):
    release = threading.Event()

    class Blocking(io.StringIO):
        def readline(self, *a):
            release.wait(5)
            return ""

    stdin = {
        "eof": io.StringIO(""),
        "no": io.StringIO("n\n"),
        "yes": io.StringIO("y\n"),
        "not_a_tty": io.StringIO("y\n"),
        "timeout": Blocking(),
    }[kind]
    a = CliApprover(stdin=stdin, out=io.StringIO(), is_tty=lambda: kind != "not_a_tty", timeout=0.2)
    try:
        assert a.ask(request()).unattended is unattended
    finally:
        release.set()


def test_the_prompt_says_who_asked_and_the_hash_does_not_depend_on_it():
    agent = make_request("fs.read_text", RiskTier.R1, ["read x"], source="the AI agent")
    person = make_request("fs.read_text", RiskTier.R1, ["read x"])
    assert agent.ops_hash == person.ops_hash
    a, out = approver("n\n")
    a.ask(agent)
    assert "requested by the AI agent" in out.getvalue()
    a, out = approver("n\n")
    a.ask(person)
    assert "requested by" not in out.getvalue()


# --- review round 1 (A24, A27) -------------------------------------------------------------


def test_the_question_says_how_many_operations_it_covers_and_the_hash_is_unchanged():
    ops = tuple(f"move {i} -> {i}b" for i in range(100))
    a, out = approver("n\n")
    r = make_request("fs.move_batch", RiskTier.R2, ops)
    a.ask(r)
    assert "Approve all 100 operations? [y/N]" in out.getvalue()
    assert r.ops_hash == ops_hash("fs.move_batch", ops)  # the same hash as before the count


def test_a_single_operation_is_asked_plainly_and_a_note_line_is_not_counted():
    a, out = approver("n\n")
    r = make_request("fs.read_text", RiskTier.R1, ["read a", "sent to host"], operations=1)
    a.ask(r)
    assert "Approve? [y/N]" in out.getvalue() and "Approve all" not in out.getvalue()
    assert (
        r.ops_hash == make_request("fs.read_text", RiskTier.R1, ["read a", "sent to host"]).ops_hash
    )


def test_ctrl_c_that_ends_the_read_with_no_input_is_cancelled_not_unattended():
    cancel = CancelToken()

    class EndsOnCtrlC:
        def readline(self):
            cancel.cancel()
            return ""

    a = CliApprover(stdin=EndsOnCtrlC(), out=io.StringIO(), is_tty=lambda: True, cancel=cancel)
    result = a.ask(request())
    assert not result.approved and result.reason == "cancelled" and not result.unattended
