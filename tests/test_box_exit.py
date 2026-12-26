"""A281: the box ends quietly although its reader thread still waits for the host."""

import json
import subprocess
import sys

from ghost.agent.record import LIMITS


def test_the_box_ends_cleanly_while_its_reader_waits(tmp_path):
    box = subprocess.Popen(
        [sys.executable, "-I", "-m", "ghost.box"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=tmp_path,
    )
    limits = {
        k: getattr(LIMITS, k)
        for k in ["model_calls", "failed_in_a_row", "same_call", "user_denials", "seconds"]
    } | {"tokens": LIMITS.tokens, "input_tokens": LIMITS.input_tokens}
    hello = {"task_id": "1a1a1a1a", "mode": "resume", "llm_url": "https://x.test/v1",
             "llm_model": "m", "limits": limits, "tasks_dir": ""}  # fmt: skip
    try:
        box.stdin.write(json.dumps(hello).encode() + b"\n")
        box.stdin.flush()
        request = json.loads(box.stdout.readline())  # "cannot": there is no saved state
        box.stdin.write(json.dumps({"id": request["id"], "ok": True}).encode() + b"\n")
        box.stdin.flush()
        box.wait(60)  # its stdin stays open, as the host's end does
        errors = box.stderr.read().decode("utf-8", "replace")
    finally:
        box.kill()
        for stream in (box.stdin, box.stdout, box.stderr):
            stream.close()
    assert "Fatal Python error" not in errors, errors[-2000:]
    assert box.returncode == 0
