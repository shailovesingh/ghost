"""The real model with memory (Phase 7): `uv run pytest -m llm` (opt-in, skipped by default).

Two "sessions" on a throwaway folder with made-up files: the first asks the model to remember a
preference (the scripted approver says yes to that exact text), the second, with a new executor
(what a new process builds), sorts the files and should follow it. Uses the owner's key and quota
(about ten requests) and sends file names from `tmp_path` to the provider. Run by the orchestrator
or the owner, never by the developer or architect agents (decision D25).
"""

import io

import pytest
from conftest import FakeApprover

from ghost.agent.graph import run_task
from ghost.agent.messages import agent_tool_names
from ghost.agent.record import format_report
from ghost.config import Settings
from ghost.executor import Executor
from ghost.llm import LLM
from ghost.storage import AuditLog
from ghost.tools import default_registry

pytestmark = pytest.mark.llm

PREFERENCE = "when I sort files, PDFs go into a folder named Papers"


def session(settings, approver):
    registry = default_registry()
    executor = Executor(
        registry,
        settings,
        AuditLog(settings.data_dir / "ghost.db"),
        approver,
        agent_tools=agent_tool_names(registry, settings),
    )
    return registry, executor


def test_a_preference_is_remembered_across_sessions_and_followed(tmp_path):
    root = (tmp_path / "scratch").resolve()
    root.mkdir()
    settings = Settings(
        allowed_roots=[root], data_dir=tmp_path / "data", desktop_apps=[], memory=True
    )
    if settings.groq_api_key is None:
        pytest.skip("no API key configured (GROQ_API_KEY)")

    # session 1: the owner asks it to remember, and approves the exact text it proposes
    approver1 = FakeApprover(approve=True)
    registry, executor = session(settings, approver1)
    first = run_task(
        f"Remember that {PREFERENCE}.", LLM(settings), executor, registry, out=io.StringIO()
    )
    report1 = format_report(first)
    remembers = [r for r in approver1.requests if r.tool == "memory.remember"]
    assert remembers, report1  # the model proposed a preference, and the owner was asked
    saved = executor.memory.preferences()[0]
    assert saved and "papers" in saved[0].text.lower() and "pdf" in saved[0].text.lower(), report1

    # session 2: a new executor and a new task that does not mention the preference
    for name in ("invoice.pdf", "report.pdf", "notes.txt"):
        (root / name).write_text("x")
    approver2 = FakeApprover(approve=True)
    registry, executor = session(settings, approver2)
    second = run_task(
        f"Sort the files in {root}: put PDFs in the right place and leave the rest.",
        LLM(settings),
        executor,
        registry,
        out=io.StringIO(),
    )
    report2 = format_report(second)
    assert second.status == "done", report2
    papers = root / "Papers"
    assert papers.is_dir(), report2
    assert sorted(p.name for p in papers.iterdir()) == ["invoice.pdf", "report.pdf"], report2
    assert (root / "notes.txt").exists(), report2
    # and the finished tasks are in the history
    # (a task that ended resumable, e.g. after a failed model request, writes no entry: show why)
    assert len(executor.memory.history(10)[0]) == 2, f"{report1}\n---\n{report2}"
