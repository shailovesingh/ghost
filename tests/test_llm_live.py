"""Live tests against the real model API: `uv run pytest -m llm` (opt-in, skipped by default).

They use the owner's key and daily quota (the free plan allows 100 requests a day; these use
about ten) and send a few file *names* from a throwaway folder to the provider. They never touch
the owner's folders (only pytest's `tmp_path`) and never the desktop (no desktop apps are listed).
Run by the owner or the orchestrator, not by the developer or architect agents (decision D25).
"""

import io

import pytest
from conftest import FakeApprover

from ghost.agent.check import run_check
from ghost.agent.graph import run_task
from ghost.agent.messages import agent_tool_names
from ghost.agent.record import format_report
from ghost.config import Settings
from ghost.executor import Executor
from ghost.llm import LLM
from ghost.storage import AuditLog
from ghost.tools import default_registry

pytestmark = pytest.mark.llm


@pytest.fixture
def live(tmp_path):
    root = (tmp_path / "scratch").resolve()
    root.mkdir()
    # settings come from the real environment and .env, except what a test must control
    settings = Settings(allowed_roots=[root], data_dir=tmp_path / "data", desktop_apps=[])
    if settings.groq_api_key is None:
        pytest.skip("no API key configured (GROQ_API_KEY)")
    return root, settings


def test_the_model_calls_a_nested_tool_with_our_schema(live):
    _, settings = live
    out = io.StringIO()
    assert run_check(LLM(settings), default_registry(), out), out.getvalue()


def test_find_the_pdf_files_end_to_end(live, tmp_path):
    root, settings = live
    for name in ("invoice.pdf", "notes.txt", "report.pdf", "photo.jpg"):
        (root / name).write_text("x")
    registry = default_registry()
    executor = Executor(
        registry,
        settings,
        AuditLog(settings.data_dir / "ghost.db"),
        FakeApprover(approve=True),
        agent_tools=agent_tool_names(registry, settings),
    )
    result = run_task(
        f"Find all PDF files in {root} and tell me their names.",
        LLM(settings),
        executor,
        registry,
        out=io.StringIO(),
    )
    report = format_report(result)
    assert result.status == "done", report
    assert any(a.tool.startswith("fs.") and a.status == "ok" for a in result.actions), report
    assert "invoice.pdf" in result.summary and "report.pdf" in result.summary, report
    assert sorted(p.name for p in root.iterdir()) == [
        "invoice.pdf",
        "notes.txt",
        "photo.jpg",
        "report.pdf",
    ]
