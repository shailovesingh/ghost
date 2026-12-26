import itertools
import os
import socket

import pytest

from ghost.config import get_settings
from ghost.platform import StopHotkey

_REAL_CONNECT = socket.socket.connect  # saved before any test patches it


@pytest.fixture(autouse=True)
def isolated_env(request, monkeypatch, tmp_path):
    """Each test sees no GHOST_*/GROQ_* variables and no .env file, and no network.

    Tests marked `llm` or `vision` (opt-in, they call the real API) are the one exception: they
    need the owner's real environment, so they build their own settings and keep the network.
    """
    if request.node.get_closest_marker("llm") or request.node.get_closest_marker("vision"):
        yield
        return

    def no_network(self, *args, **kwargs):
        raise RuntimeError("the network is off in tests: use a fake LLM or a fake transport")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket.socket, "connect_ex", no_network)
    for key in list(os.environ):
        if key.startswith(("GHOST_", "GROQ_")):
            monkeypatch.delenv(key)
    if not request.node.path.is_relative_to(Path(__file__).parent / "sandbox"):
        # the box is for tests/sandbox/ only: everywhere else `ghost do` runs the loop in-process
        # (the box's protocol is tested with a plain subprocess, `tests/box_support.py`)
        monkeypatch.setenv("GHOST_SANDBOX", "false")
    monkeypatch.chdir(tmp_path)
    # `ghost do` registers the Stop key with Windows: no test of the CLI does (the hotkey tests
    # do it themselves, briefly, with `-m desktop`)
    monkeypatch.setattr("ghost.__main__.register_stop_hotkey", lambda on_press: StopHotkey())
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def loopback(monkeypatch):
    """For tests that run a local server: `connect` works for 127.0.0.1 and ::1 only."""

    def connect(self, address):
        if address[0] not in ("127.0.0.1", "::1"):
            raise RuntimeError(f"the network is off in tests (only loopback): {address[0]}")
        return _REAL_CONNECT(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)


# --- shared fixtures for the Phase 1a tests -------------------------------------------------

import time  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402
from pathlib import Path  # noqa: E402

from ghost.agent.record import TASK_END  # noqa: E402
from ghost.config import Settings  # noqa: E402
from ghost.executor import CancelToken, Executor  # noqa: E402
from ghost.security.approval import ApprovalRequest, ApprovalResult  # noqa: E402
from ghost.storage import AuditLog  # noqa: E402
from ghost.tools import default_registry  # noqa: E402
from ghost.tools.base import ToolContext, ToolRegistry  # noqa: E402


class FakeApprover:
    """Approves (or denies) without a terminal. `hash_override` simulates a mismatched grant."""

    def __init__(self, approve: bool = True, hash_override: str | None = None) -> None:
        self.approve = approve
        self.hash_override = hash_override
        self.requests: list[ApprovalRequest] = []

    def ask(self, request: ApprovalRequest) -> ApprovalResult:
        self.requests.append(request)
        return ApprovalResult(self.approve, self.hash_override or request.ops_hash, "fake")


@dataclass
class Env:
    root: Path  # the one allowed root (inside tmp_path)
    outside: Path  # a sibling directory that is NOT allowed
    data: Path
    settings: Settings
    audit: AuditLog
    approver: FakeApprover
    cancel: CancelToken
    executor: Executor
    registry: ToolRegistry = field(default_factory=default_registry)

    def ctx(self, **kw) -> ToolContext:
        kw.setdefault("caller", "test")
        kw.setdefault("desktop_apps", frozenset(TEST_DESKTOP_APPS))
        return ToolContext(
            roots=(self.root,),
            cancel=self.cancel,
            deadline=time.monotonic() + 60,
            denied=(self.data,),
            **kw,
        )

    def run(self, tool: str, args: dict, **kw):
        return self.executor.execute(tool, args, caller="test", **kw)

    def rows(self) -> list[dict]:
        """The audit rows of tool calls, oldest first (not the row that closes an agent task)."""
        return [r for r in self.all_rows() if r["tool"] != TASK_END]

    def all_rows(self) -> list[dict]:
        return list(reversed(self.audit.latest(1000)))


# Apps the shared fixtures allow desktop input into: the FakeAdapter's default window and the
# Ghost-owned helper window of the live tests (it runs as python.exe).
TEST_DESKTOP_APPS = ("notes", "python")


def make_env(
    tmp_path: Path,
    registry: ToolRegistry | None = None,
    *,
    desktop_apps: tuple[str, ...] = TEST_DESKTOP_APPS,
    settings_kw: dict | None = None,  # more settings, e.g. {"vision": True}
    **executor_kw,
) -> Env:
    root = (tmp_path / "root").resolve()
    outside = (tmp_path / "outside").resolve()
    data = (tmp_path / "data").resolve()
    for d in (root, outside):
        d.mkdir()
    settings = Settings(
        allowed_roots=[root], data_dir=data, desktop_apps=list(desktop_apps), **(settings_kw or {})
    )
    audit = AuditLog(data / "ghost.db")
    approver, cancel = FakeApprover(), CancelToken()
    registry = registry or default_registry()
    executor = Executor(registry, settings, audit, approver, cancel=cancel, **executor_kw)
    return Env(root, outside, data, settings, audit, approver, cancel, executor, registry)


def fake_bin(monkeypatch, folder: Path) -> dict[str, str]:
    """A folder in place of the Recycle Bin: {where the item is: where it was}."""
    from ghost import platform as ghost_platform

    folder.mkdir()
    items: dict[str, str] = {}
    numbers = itertools.count()  # a name is never used twice, as in the real bin

    def recycle(path):
        item = str(folder / f"$R{next(numbers)}")
        os.rename(path, item)
        items[item] = path
        return item

    def restore(item, path):
        assert not os.path.lexists(path)
        os.rename(item, path)
        del items[item]

    monkeypatch.setattr(ghost_platform, "recycle", recycle)
    monkeypatch.setattr(ghost_platform, "restore_from_bin", restore)
    monkeypatch.setattr(ghost_platform, "bin_record", items.get)
    monkeypatch.setattr(
        ghost_platform,
        "recycle_refusal",
        lambda path, size: None if os.path.lexists(path) else "not found",
    )
    return items


@pytest.fixture
def env(tmp_path) -> Env:
    return make_env(tmp_path)


# --- the Ghost-owned eval window of Phase 5 (Windows, desktop tests only) ----------------------


@pytest.fixture
def start_vision_window():
    """Start `helpers/vision_window.py` (ten controls) and kill exactly that process afterwards.
    Returns `start(x, y) -> (title, hwnd, pid)`."""
    import contextlib
    import subprocess
    import sys
    import uuid

    script = Path(__file__).parent / "helpers" / "vision_window.py"
    started: list[subprocess.Popen] = []

    def start(x: int = 300, y: int = 200) -> tuple[str, int, int]:
        title = f"Ghost Vision Eval {uuid.uuid4().hex[:6]}"
        proc = subprocess.Popen(
            [sys.executable, str(script), title, str(x), str(y)], stdout=subprocess.PIPE, text=True
        )
        started.append(proc)
        line = proc.stdout.readline().split()  # "READY <pid> <hwnd>"
        assert line[:1] == ["READY"], f"the eval window did not start: {line}"
        return title, int(line[2]), int(line[1])

    yield start
    for proc in started:
        with contextlib.suppress(OSError):
            proc.kill()
        proc.wait(timeout=10)
        proc.stdout.close()
