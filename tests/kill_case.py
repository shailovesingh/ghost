"""Shared by the kill tests (plan section 8): a real process running a task is killed with
`os._exit` at a chosen moment, then `ghost resume` runs in a new process."""

import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

CHILD = Path(__file__).parent / "helpers" / "agent_child.py"
SRC = Path(__file__).parent.parent / "src"
NAMES = ["a", "b", "c"]


def script(root: Path):
    moves = [
        {"calls": [["fs__move", {"src": str(root / f"{n}.txt"), "dst": str(root / f"{n}2.txt")}]]}
        for n in NAMES
    ]
    return [*moves, {"finish": "done"}]


class Case:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.root, self.data, self.log = tmp / "root", tmp / "data", tmp / "events.log"
        self.root.mkdir(parents=True)
        for n in NAMES:
            (self.root / f"{n}.txt").write_text(n)

    def child(
        self, mode="run", kill=None, task_id=None, deny=False, slow_save=0, timeout=120, steps=None
    ):
        cfg = {
            "root": str(self.root),
            "data": str(self.data),
            "log": str(self.log),
            "mode": mode,
            "kill": kill,
            "task_id": task_id,
            "deny": deny,
            "slow_save": slow_save,
            "script": (steps or script)(self.root),
        }
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GHOST_", "GROQ_"))}
        env["PYTHONPATH"] = str(SRC)
        done = subprocess.run(
            [sys.executable, str(CHILD), json.dumps(cfg)],
            capture_output=True,
            text=True,
            cwd=self.tmp,
            env=env,
            timeout=timeout,
        )
        last = done.stdout.strip().splitlines()[-1:] or ["{}"]
        try:
            return done.returncode, json.loads(last[0]), done.stderr
        except ValueError:
            pytest.fail(
                f"the child printed no result (exit {done.returncode}):\n{done.stderr[-1500:]}"
            )

    def events(self):
        if not self.log.exists():
            return []
        return [line.split(" ", 2) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def task_ids(self):
        conn = sqlite3.connect(self.data / "tasks" / "index.db")
        try:
            return [r[0] for r in conn.execute("SELECT task_id FROM ghost_tasks")]
        finally:
            conn.close()

    def moved(self):
        return [n for n in NAMES if (self.root / f"{n}2.txt").exists()]

    def check_invariants(self, refilled=()):
        """Nothing moved twice; nothing moved without a question in the same process."""
        moves = [(pid, src) for kind, pid, src in self.events() if kind == "MOVE"]
        assert len({src for _, src in moves}) == len(moves), f"a move was repeated: {moves}"
        asked = set()
        for kind, pid, rest in self.events():
            if kind == "PROMPT":
                asked.add((pid, rest))
            if kind == "MOVE":
                assert any(p == pid and rest in ops for p, ops in asked), (
                    f"{rest} moved in process {pid} without a question there"
                )
        # every source is either untouched or fully moved
        for n in set(NAMES) - set(refilled):
            assert (self.root / f"{n}.txt").exists() != (self.root / f"{n}2.txt").exists()


def scenario(
    tmp: Path, kill: str, deny: bool = False, slow_save: float = 0, between=None, steps=None
):
    """Kill a run at `kill`, then resume it in a new process. `between(case)` runs in between."""
    case = Case(tmp)
    killed, _, err = case.child(kill=kill, slow_save=slow_save, steps=steps)
    assert killed == 9, f"{kill} was not reached: {err[-800:]}"
    (task_id,) = case.task_ids()
    if between is not None:
        between(case)
    code, out, err = case.child(
        "resume", task_id=task_id, deny=deny, slow_save=slow_save, steps=steps
    )
    return case, code, out, err


def _db(case: Case) -> Path:
    """The `tasks.db` of the only task there is (each task has a folder of its own)."""
    (task_id,) = case.task_ids()
    return case.data / "tasks" / task_id / "tasks.db"


def snapshot(case: Case, name: str) -> Path:
    """A copy of tasks.db as it is now (SQLite's own backup, so the WAL is included)."""
    copy = case.tmp / name
    src, dst = sqlite3.connect(_db(case)), sqlite3.connect(copy)
    src.backup(dst)
    src.close(), dst.close()
    return copy


def restore(case: Case, copy: Path) -> None:
    """Put an older tasks.db back (an old backup, or a disk that lost its last writes)."""
    path = _db(case)
    for suffix in ("", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)
    src, dst = sqlite3.connect(copy), sqlite3.connect(path)
    src.backup(dst)
    src.close(), dst.close()


def older_copy(tmp: Path, snapshot_at: int):
    """Save tasks.db after step `snapshot_at`, let the task go on until the first move has begun
    and the process dies, put the older copy back and resume from it."""
    case = Case(tmp)
    killed, _, err = case.child(kill=f"put:{snapshot_at}")
    assert killed == 9, err[-800:]
    old = snapshot(case, "old.db")
    (task_id,) = case.task_ids()
    killed, _, err = case.child("resume", task_id=task_id, kill="move_after:1")
    assert killed == 9, f"the move was not reached: {err[-800:]}"
    restore(case, old)
    code, out, err = case.child("resume", task_id=task_id)
    return case, code, out, err


def sweep(base: Path, slow_save: float = 0):
    """Die right after every saved step of a whole task, then resume in a new process. All at the
    same time: a process takes about ten seconds to start here."""
    baseline = Case(base / "baseline")
    code, out, _ = baseline.child()
    assert code == 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        jobs = {
            n: pool.submit(scenario, base / f"put{n}", f"put:{n}", slow_save=slow_save)
            for n in range(1, out["puts"])
        }
        return {n: j.result() for n, j in jobs.items()}


def check_sweep(swept):
    assert len(swept) >= 8
    for n, (case, code, out, err) in swept.items():
        if code == 2:  # died after the ending was saved: nothing is left to continue
            assert (
                "has ended" in out["cannot_resume"]
                or "before it saved a first step" in out["cannot_resume"]
            ), n
        else:
            assert code == 0, f"step {n}: {err[-1500:]}"
        case.check_invariants()
        assert case.task_ids() == [], f"step {n}: a finished task was left behind"
    assert any(len(c.moved()) == len(NAMES) for c, *_ in swept.values())
