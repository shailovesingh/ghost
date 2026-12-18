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
