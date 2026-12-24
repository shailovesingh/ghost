"""The real model writes files (Phase 9a): `uv run pytest -m llm` (opt-in, skipped by default).

Made-up files in a throwaway folder; a scripted approver says yes. Uses the owner's key and quota
(about ten requests). Run by the orchestrator or the owner, never by the agents (decision D25).
"""

import io

import pytest
from conftest import FakeApprover
from test_memory_live import session

from ghost.agent.graph import run_task
from ghost.agent.record import format_report
from ghost.config import Settings
from ghost.llm import LLM

pytestmark = pytest.mark.llm


@pytest.fixture
def do(tmp_path):
    root = (tmp_path / "scratch").resolve()
    root.mkdir()
    settings = Settings(
        allowed_roots=[root], data_dir=tmp_path / "data", desktop_apps=[], memory=False
    )
    if settings.groq_api_key is None:
        pytest.skip("no API key configured (GROQ_API_KEY)")

    def go(task):
        approver = FakeApprover(approve=True)
        registry, executor = session(settings, approver)
        result = run_task(
            task.format(root=root), LLM(settings), executor, registry, out=io.StringIO()
        )
        return result, format_report(result), [r.tool for r in approver.requests]

    return root, go


def test_a_file_is_created_and_one_line_of_it_replaced(do):
    root, go = do
    path = root / "notes.txt"
    result, report, asked = go("Create notes.txt in {root} with three lines: red, green, blue.")
    assert result.status == "done", report
    assert path.read_text(encoding="utf-8").split() == ["red", "green", "blue"], report
    assert asked == ["fs.write_text"], report

    result, report, asked = go("In {root}/notes.txt change the second line to: yellow.")
    assert result.status == "done", report
    assert path.read_text(encoding="utf-8").split() == ["red", "yellow", "blue"], report
    assert "fs.overwrite_text" in asked, report


def test_a_document_of_several_hundred_words_fits_in_one_answer(do):
    root, go = do
    result, report, _ = go(
        "Write a guide of about 900 words on keeping a home folder tidy to {root}/guide.md, "
        "with headings."
    )
    assert result.status == "done", report
    words = len((root / "guide.md").read_text(encoding="utf-8").split())
    assert words > 500, report
