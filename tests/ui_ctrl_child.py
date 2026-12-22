"""The child of `test_ui_console_signals.py`: `ghost ui`'s real `serve()` with a fake task that
asks one question. It records what happened in files, so the test can see what a real Ctrl+C or
Ctrl+Break did. Not a test itself, and never run by pytest."""

import ctypes
import os
import sys
from pathlib import Path

from ghost.api.server import serve
from ghost.config import get_settings
from ghost.security.approval import make_request
from ghost.tools.base import RiskTier

out = Path(os.environ["GHOST_CHILD_OUT"])


def launch(task, cancel, approver, lines):
    (out / "asking").write_text(task)
    answer = approver.ask(make_request("fs__move", RiskTier.R2, ["move a to b"], "agent"))
    (out / "answer").write_text(answer.reason)
    return None


if __name__ == "__main__":
    # A process that starts in a hidden console can inherit "Ctrl+C is ignored"; a person's
    # terminal does not, so this makes the child behave like one.
    ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)
    code = serve(get_settings(), launch, open_browser=False)
    (out / "after").write_text(str(code))  # `serve` came back, so the clean-up ran
    sys.exit(code)
