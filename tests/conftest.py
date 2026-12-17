import os

import pytest

from ghost.config import get_settings


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    """Each test sees no GHOST_*/GROQ_* variables and no .env file."""
    for key in list(os.environ):
        if key.startswith(("GHOST_", "GROQ_")):
            monkeypatch.delenv(key)
    monkeypatch.chdir(tmp_path)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


# --- shared fixtures for the Phase 1a tests -------------------------------------------------

import time  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402
from pathlib import Path  # noqa: E402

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
        return list(reversed(self.audit.latest(1000)))


def make_env(tmp_path: Path, registry: ToolRegistry | None = None, **executor_kw) -> Env:
    root = (tmp_path / "root").resolve()
    outside = (tmp_path / "outside").resolve()
    data = (tmp_path / "data").resolve()
    for d in (root, outside):
        d.mkdir()
    settings = Settings(allowed_roots=[root], data_dir=data)
    audit = AuditLog(data / "ghost.db")
    approver, cancel = FakeApprover(), CancelToken()
    registry = registry or default_registry()
    executor = Executor(registry, settings, audit, approver, cancel=cancel, **executor_kw)
    return Env(root, outside, data, settings, audit, approver, cancel, executor, registry)


@pytest.fixture
def env(tmp_path) -> Env:
    return make_env(tmp_path)
