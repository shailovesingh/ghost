"""`ghost memory`, `ghost history`, `ghost info` and the `ghost do` banner (Phase 7). The commands
are thin wrappers: each one runs a tool through the executor as `cli`, so each is audited and each
asking command is asked. The approver is replaced where the test answers; otherwise the real
console approver refuses (pytest is not a console)."""

import json
import sqlite3

import pytest
from conftest import FakeApprover
from fake_llm import FakeLLM, call, finish, reply

from ghost.__main__ import main
from ghost.config import get_settings
from ghost.memory import MemoryStore
from ghost.storage import AuditLog

PREF = "When you sort files, put PDFs in a folder named Papers."


@pytest.fixture
def home(monkeypatch, tmp_path):
    root = (tmp_path / "root").resolve()
    root.mkdir()
    monkeypatch.setenv("GHOST_ALLOWED_ROOTS", json.dumps([str(root)]))
    monkeypatch.setenv("GHOST_DATA_DIR", str(tmp_path / "data"))
    return tmp_path


def answer(monkeypatch, approve=True):
    approver = FakeApprover(approve)
    monkeypatch.setattr("ghost.__main__.CliApprover", lambda cancel=None: approver)
    return approver


def store(home):
    return MemoryStore(home / "data")


def audit(home):
    return list(reversed(AuditLog(home / "data" / "ghost.db").latest(100)))


def raw_bytes(home):
    return b"".join(p.read_bytes() for p in sorted((home / "data").glob("memory.db*")))


def seed(home, task="move the March invoice", summary="moved it", **kw):
    return store(home).add_history(
        task_id="0a0a0a0a",
        task=task,
        status=kw.pop("status", "done"),
        record="[1] fs.move a b\n      ok (verified), audit #1",
        summary=summary,
        resumed=False,
    )


# --- ghost memory ---------------------------------------------------------------------------


def test_memory_with_nothing_stored(home, capsys):
    assert main(["memory"]) == 0
    assert "No preferences" in capsys.readouterr().out


def test_add_is_asked_saved_listed_and_audited(home, monkeypatch, capsys):
    approver = answer(monkeypatch)
    assert main(["memory", "add", PREF]) == 0
    assert "Saved as preference 1" in capsys.readouterr().out
    (request,) = approver.requests
    assert request.tool == "memory.remember" and json.dumps(PREF) in request.ops[0]
    assert request.source == ""  # a person asked, not the agent
    assert main(["memory"]) == 0
    assert f"[1] {PREF}  (owner," in capsys.readouterr().out
    rows = audit(home)
    assert [(r["tool"], r["caller"], r["status"], r["approved"]) for r in rows] == [
        ("memory.remember", "cli", "ok", 1),
        ("memory.list", "cli", "ok", None),
    ]


def test_add_without_a_console_saves_nothing(home, capsys):
    assert main(["memory", "add", PREF]) == 3  # the console approver: stdin is not a terminal
    assert "denied" in capsys.readouterr().err
    assert store(home).preferences() == ([], 0)
    assert [r["status"] for r in audit(home)] == ["denied"]


def test_a_no_at_the_prompt_saves_nothing(home, monkeypatch, capsys):
    answer(monkeypatch, approve=False)
    assert main(["memory", "add", PREF]) == 3
    assert store(home).preferences() == ([], 0) and PREF.encode() not in raw_bytes(home)


def test_a_secret_is_refused_without_a_question(home, monkeypatch, capsys):
    approver = answer(monkeypatch)
    assert main(["memory", "add", "my key is gsk_abcdefgh12345678"]) == 1
    assert "secret" in capsys.readouterr().err
    assert approver.requests == [] and store(home).preferences() == ([], 0)


def test_forget_one_and_forget_all_are_asked_and_remove_the_words(home, monkeypatch, capsys):
    s = store(home)
    s.add_preference("keep the okapistrobe", "owner")
    s.add_preference("drop the narwhalflag", "owner")
    approver = answer(monkeypatch)
    assert main(["memory", "forget", "2"]) == 0
    assert "Forgot 1" in capsys.readouterr().out
    assert "preference number 2" in approver.requests[0].ops[0]
    assert b"narwhalflag" not in raw_bytes(home) and b"okapistrobe" in raw_bytes(home)
    assert main(["memory", "forget", "--all"]) == 0
    assert "ALL preferences" in approver.requests[1].ops[0]
    assert b"okapistrobe" not in raw_bytes(home)
    assert s.preferences() == ([], 0)


@pytest.mark.parametrize(
    ("argv", "tool", "word"),
    [
        (["memory", "forget", "--all"], "memory.forget", "okapistrobe"),
        (["history", "forget", "--all"], "history.forget", "quuxlamp"),
    ],
)
def test_forget_warns_and_audits_when_another_program_keeps_the_old_text(
    home, monkeypatch, capsys, argv, tool, word
):
    """A131: the rows go, the warning is printed, the audit row says it, and the text really is
    still in the file while the other program holds it."""
    monkeypatch.setattr(MemoryStore, "_timeout", 0.2)
    s = store(home)
    s.add_preference("drop the okapistrobe", "owner")
    seed(home, task="the quuxlamp one")
    answer(monkeypatch)
    reader = sqlite3.connect(s.path)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM preferences").fetchall()
        reader.execute("SELECT * FROM history").fetchall()
        assert main(argv) == 0  # the rows are deleted: that part succeeded
        out = capsys.readouterr()
        assert "Forgot 1" in out.out
        assert "Warning: the rows are deleted, but their old text stays in memory.db" in out.err
        assert word.encode() in raw_bytes(home)
        row = [r for r in audit(home) if r["tool"] == tool][-1]
        assert "old text stays in memory.db" in str(row)
    finally:
        reader.close()
    assert main(argv) == 0 and "Warning" not in capsys.readouterr().err  # nothing left to forget


def test_forget_needs_a_number_or_all_and_a_real_number(home, monkeypatch, capsys):
    approver = answer(monkeypatch)
    assert main(["memory", "forget"]) == 2
    assert main(["memory", "forget", "1", "--all"]) == 2
    assert approver.requests == []  # refused before anything was asked
    assert main(["memory", "forget", "7"]) == 1
    assert "no preference with the number 7" in capsys.readouterr().err


def test_a_denied_forget_keeps_the_preference(home, monkeypatch):
    store(home).add_preference(PREF, "owner")
    answer(monkeypatch, approve=False)
    assert main(["memory", "forget", "--all"]) == 3
    assert len(store(home).preferences()[0]) == 1


# --- ghost history --------------------------------------------------------------------------


def test_history_shows_entries_with_the_summary_labelled_as_a_claim(home, capsys):
    seed(home)
    assert main(["history"]) == 0
    out = capsys.readouterr().out
    assert "[done]  move the March invoice" in out
    assert "Ghost's record:" in out and "fs.move a b" in out
    assert "The model's summary (its own claim, not checked by Ghost):" in out
    assert "| moved it" in out
    assert [(r["tool"], r["caller"]) for r in audit(home)] == [("memory.search", "cli")]


def test_history_with_nothing_and_with_a_limit(home, capsys):
    assert main(["history"]) == 0 and "No history yet" in capsys.readouterr().out
    for i in range(3):
        seed(home, task=f"task number {i}")
    assert main(["history", "--limit", "2"]) == 0
    out = capsys.readouterr().out
    assert "task number 2" in out and "task number 1" in out and "task number 0" not in out
    assert main(["history", "--limit", "11"]) == 1  # more than the tool allows: refused


def test_history_search_finds_stems_and_says_when_nothing_matches(home, capsys):
    seed(home, task="find every invoice")
    seed(home, task="list my downloads")
    assert main(["history", "search", "invoices"]) == 0
    out = capsys.readouterr().out
    assert "find every invoice" in out and "list my downloads" not in out
    assert main(["history", "search", "receipt"]) == 0
    assert "No matching history" in capsys.readouterr().out
    assert main(["history", "search", "!!!"]) == 1
    assert "invalid" in capsys.readouterr().err


def test_history_output_cannot_redraw_the_terminal(home, capsys):
    seed(home, task="evil \x1b[2J\x1b[31m task", summary="line\x1b]0;title\x07")
    assert main(["history"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\x07" not in out and "\\x1b" in out


def test_history_forget_is_asked_and_removes_the_words(home, monkeypatch, capsys):
    seed(home, task="the quuxlamp one")
    seed(home, task="the plumbus one")
    approver = answer(monkeypatch)
    assert main(["history", "forget", "1"]) == 0
    assert "history entry number 1" in approver.requests[0].ops[0]
    assert b"quuxlamp" not in raw_bytes(home) and b"plumbus" in raw_bytes(home)
    assert main(["history", "forget", "--all"]) == 0
    assert b"plumbus" not in raw_bytes(home)
    assert main(["history", "forget"]) == 2
    assert [r["tool"] for r in audit(home)].count("history.forget") == 2


def test_history_forget_without_a_console_deletes_nothing(home):
    seed(home)
    assert main(["history", "forget", "--all"]) == 3
    assert store(home).count("history") == 1


# --- the off switch and the banners ---------------------------------------------------------


def test_with_memory_off_the_commands_are_refused_and_no_file_is_made(home, monkeypatch, capsys):
    monkeypatch.setenv("GHOST_MEMORY", "false")
    approver = answer(monkeypatch)
    for argv in (["memory"], ["memory", "add", PREF], ["history"], ["history", "forget", "--all"]):
        assert main(argv) == 3, argv
        err = capsys.readouterr().err
        assert "memory is off" in err
        assert "denied: denied" not in err  # the status is said once (A134)
    assert approver.requests == []
    assert not list((home / "data").glob("memory.db*"))


def test_info_says_whether_memory_is_on(home, monkeypatch, capsys):
    assert main(["info"]) == 0
    assert "Memory:    on" in capsys.readouterr().out
    assert main(["info", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["config"]["memory"] is True
    monkeypatch.setenv("GHOST_MEMORY", "false")
    get_settings.cache_clear()
    assert main(["info"]) == 0
    assert "Memory:    off" in capsys.readouterr().out
    assert not list((home / "data").glob("memory.db*"))  # `info` never opens it


def test_tools_lists_the_memory_tools_with_their_tiers(capsys):
    assert main(["tools"]) == 0
    out = capsys.readouterr().out
    for name, tier in (
        ("memory.remember", "R2"),
        ("memory.search", "R1"),
        ("memory.list", "R0"),
        ("memory.forget", "R2"),
        ("history.forget", "R2"),
    ):
        assert any(line.startswith(name) and f" {tier} " in line for line in out.splitlines())


class _Model(FakeLLM):
    model = "fake/model"


def use(monkeypatch, *script):
    llm = _Model(*script)
    monkeypatch.setattr("ghost.__main__._make_llm", lambda settings: llm)
    return llm


def test_the_agent_banner_says_memory_is_on_or_off(home, monkeypatch, capsys):
    use(monkeypatch, reply(finish("failed", "nothing")))
    main(["do", "x"])
    assert "memory: on" in capsys.readouterr().err
    monkeypatch.setenv("GHOST_MEMORY", "false")
    get_settings.cache_clear()
    use(monkeypatch, reply(finish("failed", "nothing")))
    main(["do", "x"])
    assert "memory: off." in capsys.readouterr().err


def test_the_banner_says_when_the_memory_file_could_not_be_opened(home, monkeypatch, capsys):
    (home / "data").mkdir()
    (home / "data" / "memory.db").write_bytes(b"not a database " * 300)
    use(monkeypatch, reply(finish("failed", "nothing")))
    main(["do", "x"])
    assert "memory: off (memory.db: DatabaseError" in capsys.readouterr().err


def test_ghost_do_writes_the_history_and_the_next_do_uses_the_preference(home, monkeypatch, capsys):
    answer(monkeypatch)  # the owner approves the model's proposal
    use(
        monkeypatch,
        reply(call("memory__remember", {"text": PREF})),
        reply(finish("done", "I will remember that", [1])),
    )
    assert main(["do", "remember how I sort"]) == 0
    capsys.readouterr()
    llm = use(monkeypatch, reply(finish("done", "nothing to do")))
    assert main(["do", "sort my files"]) == 0
    assert "[1] " + PREF in llm.seen[0][0]["content"]
    capsys.readouterr()
    assert main(["history"]) == 0
    out = capsys.readouterr().out
    assert "remember how I sort" in out and "sort my files" in out
    assert "memory.remember" in out and PREF not in out  # the text is a preference, not history
