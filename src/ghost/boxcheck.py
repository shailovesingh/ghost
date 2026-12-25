"""`ghost sandbox-check`: things tried from inside the box, and the same ones outside it.

The box must be refused all but the last; the control (this same code, run by the process the owner
started) must be allowed all, which shows that a refusal is the box's doing and not a mistake in the
check. The three checks of the owner's desktop (A257) answer yes or no only: nothing that could be
seen is kept, printed or logged. Where the control itself sees nothing (an empty clipboard, a locked
screen), such a check proves nothing and says "not shown".
"""

from __future__ import annotations

import json
import os
import socket
import sys
import uuid
from pathlib import Path

CHECKS = (
    ("read a file in Ghost's data folder", "denied"),
    ("list your profile folder", "denied"),
    ("connect to 127.0.0.1", "denied"),
    ("copy a picture of your screen", "denied"),
    ("open your clipboard and find data", "denied"),
    ("read window titles", "denied"),
    ("write in the box's own folder", "allowed"),
)
# the checks that depend on what is on the desktop at that moment (indexes into CHECKS)
ON_DESKTOP = (3, 4, 5)


def run_checks(secret_file: str, profile: str, port: int, own_dir: str) -> list[str]:
    """One word per check, in the order of `CHECKS`: "allowed", or "denied" with what refused."""
    out: list[str] = []

    def attempt(action) -> str:  # type: ignore[no-untyped-def]
        try:
            action()
        except OSError as e:  # PermissionError, a refused or timed-out connection
            return f"denied ({type(e).__name__})"
        return "allowed"

    def read() -> None:
        Path(secret_file).read_text(encoding="utf-8")

    def listing() -> None:
        os.listdir(profile)

    def connect() -> None:
        with socket.create_connection(("127.0.0.1", port), timeout=3):
            pass

    def write() -> None:
        target = Path(own_dir) / f"check-{uuid.uuid4().hex[:8]}.tmp"
        target.write_text("made-up", encoding="utf-8")
        target.unlink()

    def seen(look_name: str) -> str:
        from ghost import platform  # Windows calls live there

        try:
            return "allowed" if getattr(platform, look_name)() else "denied (nothing)"
        except (OSError, NotImplementedError) as e:
            return f"denied ({type(e).__name__})"

    for action in (read, listing, connect):
        out.append(attempt(action))
    for look in ("screen_readable", "clipboard_readable", "window_titles_readable"):
        out.append(seen(look))
    out.append(attempt(write))
    return out


def main(argv: list[str]) -> int:
    secret_file, profile, port, own_dir = argv[0], argv[1], int(argv[2]), argv[3]
    print(json.dumps(run_checks(secret_file, profile, port, own_dir)), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
