"""`ghost sandbox-check`: four things tried from inside the box, and the same four outside it.

The box must be refused the first three and allowed the last; the control (this same code, run by
the process the owner started) must be allowed all four, which shows that a refusal is the box's
doing and not a mistake in the check. Stdlib only: the box runs it with nothing else installed.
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
    ("write in the box's own folder", "allowed"),
)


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

    for action in (read, listing, connect, write):
        out.append(attempt(action))
    return out


def main(argv: list[str]) -> int:
    secret_file, profile, port, own_dir = argv[0], argv[1], int(argv[2]), argv[3]
    print(json.dumps(run_checks(secret_file, profile, port, own_dir)), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
