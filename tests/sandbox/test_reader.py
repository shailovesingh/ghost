"""The reader box (`-m sandbox`, Windows): the real AppContainer of `ghost.reader`, started as
`documents.box_reader` starts it, but under a throwaway profile."""

import sys

import pytest
from doc_support import docx, p, pdf, xlsx
from real_box import _real_box_fixture  # noqa: F401  (the fixture `real_box`)

from ghost import documents, sandbox
from ghost import platform as ghost_platform
from ghost.tools.base import ToolError

pytestmark = [
    pytest.mark.sandbox,
    pytest.mark.skipif(sys.platform != "win32", reason="the box is a Windows AppContainer"),
]


@pytest.fixture
def reader(tmp_path, real_box, monkeypatch):
    """`box_reader` with the session's throwaway profile and runtime copy."""
    layout = real_box.layout(tmp_path / "data")
    monkeypatch.setattr(sandbox, "READER_PROFILE", real_box.name)
    monkeypatch.setattr(sandbox, "prepare", lambda data_dir: (layout, real_box.sid, None))
    return documents.box_reader(layout.data_dir, True)


def test_the_real_box_reads_each_kind(reader):
    for data, kind in (
        (pdf(["three months"]), "pdf"),
        (docx(p("three months")), "docx"),
        (xlsx({"a": '<row><c t="str"><v>three months</v></c></row>'}), "xlsx"),
    ):
        text, complete = reader(data, kind, lambda: None)
        assert "three months" in text and complete


def test_the_real_box_refuses_a_damaged_document_and_leaves_no_desktop(reader):
    before = set(ghost_platform.box_desktops())
    with pytest.raises(ToolError, match="damaged"):
        reader(b"%PDF-1.7\nnothing", "pdf", lambda: None)
    assert set(ghost_platform.box_desktops()) - before == set()


def test_the_memory_limit_holds_before_the_reader_runs(tmp_path, real_box):
    layout = real_box.layout(tmp_path / "data")
    process = ghost_platform.start_in_appcontainer(
        layout.python,
        ["-I", "-S", "-B", str(layout.boot), "box_probe", "eat"],
        layout.runtime,
        sandbox.box_environment(layout, "8a8a8a8a"),
        real_box.sid,
        memory_limit=128 << 20,
    )
    try:
        held = int(process.stdout.readline())
        assert 0 < held < 128, held
    finally:
        process.close()


def test_the_reader_reaches_nothing(tmp_path, real_box):
    layout = real_box.layout(tmp_path / "data")
    secret = tmp_path / "secret.txt"
    secret.write_text("made up")
    process = ghost_platform.start_in_appcontainer(
        layout.python,
        ["-I", "-S", "-B", str(layout.boot), "box_probe", "reach", str(tmp_path), "secret.txt"],
        layout.runtime,
        sandbox.box_environment(layout, "8b8b8b8b"),
        real_box.sid,
        memory_limit=documents.MEMORY_LIMIT,
    )
    try:
        line = process.stdout.readline()
    finally:
        process.close()
    assert b'"ok"' not in line, line


def test_the_reader_s_own_profile_can_run_the_shared_copy(tmp_path, real_box, monkeypatch):
    """What `sandbox.prepare` does: one runtime copy, granted to the agent's box and the reader."""
    name = f"{real_box.name}-reader"
    other = ghost_platform.appcontainer_create(name)
    try:
        layout = sandbox.BoxLayout(tmp_path / "data")
        sandbox.build_runtime(layout, real_box.sid, also=(other,))
        monkeypatch.setattr(sandbox, "READER_PROFILE", name)
        monkeypatch.setattr(sandbox, "prepare", lambda data_dir: (layout, real_box.sid, None))
        text, complete = documents.box_reader(layout.data_dir, True)(
            pdf(["own profile"]), "pdf", lambda: None
        )
        assert "own profile" in text and complete
    finally:
        ghost_platform.appcontainer_delete(name)
