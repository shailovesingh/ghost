"""`fs.write_text` and `fs.overwrite_text` (Phase 9a, D63): what is shown, what is written, what is
kept, and every way it must refuse. Made-up files in tmp_path only."""

import codecs
import hashlib
import io
import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest
from conftest import make_env
from fake_llm import FakeLLM, call, finish, reply

from ghost import undo
from ghost.__main__ import _forget_expired
from ghost.agent.ending import _NOT_KEPT, _for_history
from ghost.agent.graph import run_task
from ghost.agent.messages import History, agent_tool_names, assistant_message
from ghost.agent.record import ActionRecord, format_actions, shown, shown_args
from ghost.agent.store import TaskStore, forget_tasks
from ghost.api.approver import WebApprover
from ghost.llm import MAX_COMPLETION_TOKENS, REQUEST_TOKENS, answer_room
from ghost.security import paths as paths_mod
from ghost.security.approval import CliApprover, make_request, printable, reminder
from ghost.tools import default_registry
from ghost.tools import filesystem as fs_mod
from ghost.tools.base import CancelToken, Observation, RiskTier

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows file behaviour")


def write(env, path, text, **kw):
    return env.run("fs.write_text", {"path": str(path), "text": text}, **kw)


def overwrite(env, path, text, **kw):
    return env.run("fs.overwrite_text", {"path": str(path), "text": text}, **kw)


def ops(env) -> list[str]:
    return list(env.approver.requests[-1].ops)


def shown_text(env) -> list[str]:
    return [line[2:] for line in ops(env) if line.startswith("| ")]


def backups(env, task="cli") -> list[tuple[dict, bytes]]:
    folder = env.data / "undo" / task
    return [
        (entry, p.with_suffix(".old").read_bytes())
        for p in sorted(folder.glob("*.json"))
        for entry in json.loads(p.read_text("utf-8"))["entries"]
        if entry["op"] == "replaced"
    ]


def leftovers(folder: Path) -> list[str]:
    return [p.name for p in folder.iterdir() if p.name.startswith(".ghost-")]


@pytest.fixture
def old(env) -> Path:
    path = env.root / "notes.txt"
    path.write_bytes(b"one\ntwo\nthree\n")
    return path


# --- create ----------------------------------------------------------------------------------


def test_a_new_file_is_shown_whole_and_written_as_given(env):
    path = env.root / "new.txt"
    text = "first\r\nsecond \u00e9\r\n"
    obs = write(env, path, text)
    assert obs.ok and obs.verified and path.read_bytes() == text.encode()
    request = env.approver.requests[-1]
    assert request.risk is RiskTier.R2 and request.operations == 1
    assert f"create the new file {path}" in ops(env)
    assert any("18 bytes, 2 line(s), line ends: CR LF" in line for line in ops(env))
    assert shown_text(env) == ["first", "second \u00e9"]
    assert not any(line.startswith("WARNING") for line in ops(env))
    assert obs.data == {
        "path": str(path),
        "bytes": 18,
        "sha256": hashlib.sha256(text.encode()).hexdigest(),
        "bom": False,
    }


@pytest.mark.parametrize(
    ("text", "summary"),
    [
        ("", "0 bytes: an empty file"),
        ("a", "1 bytes, 1 line(s), line ends: none; no line break after the last line"),
        ("\n", "1 bytes, 1 line(s), line ends: LF; the last line ends with a line break"),
        ("a\r\nb\nc", "6 bytes, 3 line(s), line ends: mixed; no line break after the last line"),
    ],
)
def test_the_summary_says_how_the_text_ends(env, text, summary):
    assert write(env, env.root / "x.txt", text).ok
    assert summary in ops(env)
    assert (env.root / "x.txt").read_bytes() == text.encode()


def test_every_line_is_marked_escaped_and_complete(env):
    imitation = "create the new file C:\\Windows\\evil.exe"
    text = f"\x1b[2J\u202egnp.exe\n{imitation}\n| Approve? y\n{'w' * 5000}\na\u2028b\n"
    assert write(env, env.root / "x.txt", text).ok
    lines = ops(env)
    assert shown_text(env) == text[:-1].split("\n")  # U+2028 does not start a new line
    assert imitation not in lines and f"| {imitation}" in lines
    printed = [printable(line) for line in lines]
    assert r"| \x1b[2J\u202egnp.exe" in printed and r"| a\u2028b" in printed
    assert "| " + "w" * 5000 in printed


@pytest.mark.parametrize("name", ["a.ps1", "b.BAT", "c.lnk", "d.py", ".bat"])
def test_a_file_type_that_can_run_code_is_warned_about_first(env, name):
    assert write(env, env.root / name, "x").ok
    assert ops(env)[0].startswith("WARNING:") and "run code" in ops(env)[0]


@pytest.mark.parametrize(
    ("text", "why"),
    [("x" * (64 * 1024 + 1), "limit is 65536"), ("a\0b", "NUL"), ("a\ud800", "surrogate")],
)
def test_text_that_cannot_be_written_is_an_invalid_argument(env, text, why):
    obs = write(env, env.root / "x.txt", text)
    assert obs.status == "invalid" and not env.approver.requests
    assert not (env.root / "x.txt").exists()
    if why != "surrogate":  # pydantic itself may refuse a surrogate before our check
        assert why in obs.error


def test_text_of_exactly_the_limit_is_written(env):
    assert write(env, env.root / "x.txt", "x" * (64 * 1024)).ok


def test_each_tool_on_the_wrong_case_names_the_other_and_asks_nothing(env, old):
    obs = write(env, old, "x")
    assert obs.status == "error" and "fs.overwrite_text" in obs.error  # a mistake (A169)
    obs = overwrite(env, env.root / "none.txt", "x")
    assert obs.status == "error" and "fs.write_text" in obs.error
    assert not env.approver.requests and old.read_bytes() == b"one\ntwo\nthree\n"


def test_a_missing_parent_and_a_folder_outside_are_refused(env):
    assert "parent directory" in write(env, env.root / "no" / "x.txt", "x").error
    assert write(env, env.outside / "x.txt", "x").status == "denied"
    assert not env.approver.requests and not list(env.outside.iterdir())


def test_a_rejected_write_creates_nothing(env):
    env.approver.approve = False
    assert write(env, env.root / "x.txt", "x").status == "denied"
    assert not (env.root / "x.txt").exists()


def test_a_file_created_while_the_prompt_is_open_is_not_touched(env):
    path = env.root / "x.txt"
    env.approver.ask = _meanwhile(env, lambda: path.write_text("theirs"))
    obs = write(env, path, "mine")
    assert obs.status == "denied" and path.read_text() == "theirs"


def _meanwhile(env, change):
    real = type(env.approver).ask.__get__(env.approver)

    def ask(request):
        change()
        return real(request)

    return ask


# --- replace ---------------------------------------------------------------------------------


def test_replacing_is_r3_with_the_diff_and_keeps_the_old_version(env, old):
    obs = overwrite(env, old, "one\nTWO\nthree\n", task_id="ab12cd34")
    assert obs.ok and obs.verified and old.read_bytes() == b"one\nTWO\nthree\n"
    request = env.approver.requests[-1]
    assert request.risk is RiskTier.R3 and request.operations == 1
    sha = hashlib.sha256(b"one\ntwo\nthree\n").hexdigest()
    assert f"the old file: 14 bytes, SHA-256 {sha}" in ops(env)
    assert "~ -two" in ops(env) and "~ +TWO" in ops(env)
    assert shown_text(env) == ["one", "TWO", "three"]
    ((record, kept),) = backups(env, "ab12cd34")
    assert kept == b"one\ntwo\nthree\n"
    assert record["path"] == str(old) and record["old_sha256"] == sha
    assert record["new_sha256"] == hashlib.sha256(b"one\nTWO\nthree\n").hexdigest()
    assert not leftovers(env.root)


def test_the_old_text_is_in_the_prompt_and_nowhere_else(env):
    path = env.root / "secretish.txt"
    path.write_text("OLD-PRIVATE-4412\nkeep\n")
    obs = overwrite(env, path, "new\nkeep\n")
    assert obs.ok and "~ -OLD-PRIVATE-4412" in ops(env)
    assert "OLD-PRIVATE" not in obs.model_dump_json()
    assert "OLD-PRIVATE" not in json.dumps(env.all_rows())


def test_a_change_longer_than_the_new_text_is_only_counted(env):
    path = env.root / "big.txt"
    path.write_text("".join(f"old line number {i}\n" for i in range(300)))
    assert overwrite(env, path, "short\n").ok
    assert "the change is longer than the new text: 300 line(s) removed, 1 added" in ops(env)
    assert not any(line.startswith("~") for line in ops(env)) and shown_text(env) == ["short"]


def test_the_byte_order_mark_is_kept(env):
    path = env.root / "bom.txt"
    path.write_bytes(codecs.BOM_UTF8 + b"a\n")
    obs = overwrite(env, path, "b\n")
    assert obs.ok and obs.verified and path.read_bytes() == codecs.BOM_UTF8 + b"b\n"
    assert "the file's byte order mark is kept" in ops(env)
    assert "~ -a" in ops(env)  # the mark is not part of the first line


def test_a_change_of_line_ends_is_said(env):
    path = env.root / "crlf.txt"
    path.write_bytes(b"a\r\nb\r\n")
    assert overwrite(env, path, "a\nb\n").ok
    assert "the line ends change: CR LF -> LF" in ops(env) and path.read_bytes() == b"a\nb\n"


def test_an_empty_new_text_empties_the_file(env, old):
    assert overwrite(env, old, "").ok and old.read_bytes() == b""
    assert backups(env)[0][1] == b"one\ntwo\nthree\n"


@pytest.mark.parametrize(
    ("content", "why"),
    [
        (b"a\0b", "NUL"),
        (b"\xff\xfe\x41", "not UTF-8"),
        (b"x" * (1024 * 1024 + 1), "larger than"),
    ],
)
def test_a_file_that_is_not_small_utf8_text_is_refused(env, content, why):
    path = env.root / "f.txt"
    path.write_bytes(content)
    obs = overwrite(env, path, "x")
    assert obs.status == "error" and why in obs.error and not env.approver.requests
    assert path.read_bytes() == content


def test_a_read_only_file_and_a_directory_are_refused(env, old):
    os.chmod(old, stat.S_IREAD)
    try:
        assert "read-only" in overwrite(env, old, "x").error
    finally:
        os.chmod(old, stat.S_IREAD | stat.S_IWRITE)
    assert "not a regular file" in overwrite(env, env.root, "x").error
    assert not env.approver.requests


def test_a_link_out_of_the_folders_is_refused(env):
    (env.outside / "s.txt").write_text("outside")
    link = env.root / "link.txt"
    try:
        os.symlink(env.outside / "s.txt", link)
    except OSError:
        pytest.skip("symlinks not permitted here")
    assert overwrite(env, link, "x").status == "denied"
    assert (env.outside / "s.txt").read_text() == "outside"


@windows_only
def test_a_junction_out_of_the_folders_is_refused(env):
    import _winapi

    (env.outside / "s.txt").write_text("outside")
    _winapi.CreateJunction(str(env.outside), str(env.root / "j"))
    try:
        assert overwrite(env, env.root / "j" / "s.txt", "x").status == "denied"
        assert write(env, env.root / "j" / "new.txt", "x").status == "denied"
    finally:
        os.rmdir(env.root / "j")
    assert [p.name for p in env.outside.iterdir()] == ["s.txt"]


@pytest.mark.parametrize(
    "change",
    [
        lambda p: p.write_bytes(b"one\ntwo\nthree\nmy own edit\n"),
        lambda p: p.write_bytes(b"ONE\ntwo\nthree\n"),  # the same size
        lambda p: p.unlink(),
    ],
)
def test_a_file_changed_or_deleted_while_the_prompt_is_open_is_refused(env, old, change):
    env.approver.ask = _meanwhile(env, lambda: change(old))
    obs = overwrite(env, old, "new\n")
    assert obs.status == "denied" and "changed while" in obs.error
    assert not old.exists() or old.read_bytes() != b"new\n"
    assert not backups(env)


def test_a_file_changed_just_before_the_replacement_is_left_alone(env, old, monkeypatch):
    real = fs_mod._write_new_file

    def write_then_edit(path, data):
        created = real(path, data)
        old.write_bytes(b"edited now\n")
        return created

    monkeypatch.setattr(fs_mod, "_write_new_file", write_then_edit)
    obs = overwrite(env, old, "new\n")
    assert obs.status == "denied" and "changed while" in obs.error
    assert old.read_bytes() == b"edited now\n" and not leftovers(env.root)


def test_if_the_old_version_cannot_be_kept_nothing_changes(env, old):
    (env.data / "undo").write_text("a file where the folder should be")
    obs = overwrite(env, old, "new\n")
    assert obs.status == "error" and "nothing was changed" in obs.error
    assert old.read_bytes() == b"one\ntwo\nthree\n" and not leftovers(env.root)


def test_if_the_replacement_fails_the_file_stays_and_no_temporary_file_is_left(
    env, old, monkeypatch
):
    replace = os.replace

    def fail(src, dst):
        if Path(dst) == old:  # the undo record is saved first, the same way
            raise PermissionError("in use")
        replace(src, dst)

    monkeypatch.setattr(fs_mod.os, "replace", fail)
    obs = overwrite(env, old, "new\n")
    assert obs.status == "error" and "could not replace" in obs.error
    assert old.read_bytes() == b"one\ntwo\nthree\n" and not leftovers(env.root)


def test_a_new_file_that_fails_half_way_is_removed(env, monkeypatch):
    def fail(fd):
        raise OSError("disk full")

    monkeypatch.setattr(fs_mod.os, "fsync", fail)
    obs = write(env, env.root / "x.txt", "abc")
    assert obs.status == "error" and not (env.root / "x.txt").exists()


@pytest.mark.parametrize("tool", [write, overwrite])
def test_verify_catches_a_file_that_does_not_hold_the_approved_text(env, old, tool, monkeypatch):
    real = fs_mod._write_new_file
    monkeypatch.setattr(fs_mod, "_write_new_file", lambda p, data: real(p, data + b"extra"))
    obs = tool(env, env.root / "x.txt" if tool is write else old, "new\n")
    assert not obs.ok and obs.verified is False and "verification failed" in obs.error


def test_a_handle_that_is_not_the_approved_file_writes_nothing(env, monkeypatch):
    monkeypatch.setattr(fs_mod, "final_path", lambda fd: str(env.outside / "other.txt"))
    obs = write(env, env.root / "x.txt", "abc")
    assert obs.status == "denied" and not (env.root / "x.txt").exists()


def test_a_replaced_hard_link_is_said_and_leaves_the_other_name_alone(env, old):
    try:
        os.link(old, env.root / "other.txt")
    except OSError:
        pytest.skip("hard links not supported here")
    assert overwrite(env, old, "new\n").ok
    assert any("hard links" in line for line in ops(env))
    assert (env.root / "other.txt").read_bytes() == b"one\ntwo\nthree\n"


# --- places that run by themselves -----------------------------------------------------------


@pytest.fixture
def documents(env, monkeypatch) -> Path:
    """The made-up Documents folder, inside the allowed root, where "Windows says" it is."""
    folder = env.root / "OneDrive" / "Documents"
    folder.mkdir(parents=True)
    monkeypatch.setattr(paths_mod, "known_folder", lambda name: folder)
    startup = env.root / "appdata" / "Microsoft/Windows/Start Menu/Programs/Startup"
    startup.mkdir(parents=True)
    monkeypatch.setenv("APPDATA", str(env.root / "appdata"))
    return folder


@pytest.mark.parametrize(
    "where",
    [
        "OneDrive/Documents/PowerShell/Microsoft.PowerShell_profile.ps1",
        "OneDrive/Documents/WindowsPowerShell/profile.ps1",
        pytest.param(
            "OneDrive/Documents/POWERSHELL",
            marks=pytest.mark.skipif(
                sys.platform != "win32", reason="another folder where case matters"
            ),
        ),
        "appdata/Microsoft/Windows/Start Menu/Programs/Startup/run.bat",
        "desktop.ini",
        "sub/AutoRun.inf",
    ],
)
def test_nothing_is_written_or_moved_into_a_place_that_runs_by_itself(env, documents, where):
    target = env.root / where
    target.parent.mkdir(parents=True, exist_ok=True)
    (env.root / "src.txt").write_text("x")
    for obs in (
        write(env, target, "x"),
        overwrite(env, target, "x"),
        env.run("fs.move", {"src": str(env.root / "src.txt"), "dst": str(target)}),
        env.run("fs.make_dir", {"path": str(target)}),
    ):
        assert obs.status == "denied" and obs.denied_by == "policy", obs
    assert not env.approver.requests and not target.exists()


def test_a_folder_that_holds_such_a_place_cannot_be_moved_and_it_can_still_be_read(env, documents):
    profile = documents / "PowerShell" / "p.ps1"
    profile.parent.mkdir()
    profile.write_text("echo hi")
    obs = env.run("fs.move", {"src": str(documents), "dst": str(env.root / "elsewhere")})
    assert obs.status == "denied" and "contains a place" in obs.error
    obs = env.run("fs.move", {"src": str(profile), "dst": str(env.root / "p.ps1")})
    assert obs.status == "denied"
    assert env.run("fs.read_text", {"path": str(profile)}).data["text"] == "echo hi"


def test_ghosts_data_folder_cannot_be_written(tmp_path):
    env = make_env(tmp_path)
    inside = env.root / "data"
    from ghost.executor import Executor

    settings = env.settings.model_copy(update={"data_dir": inside})
    env.executor = Executor(env.registry, settings, env.audit, env.approver)
    inside.mkdir(exist_ok=True)
    for name in ("folders.json", "x.txt"):
        assert write(env, inside / name, "{}").status == "denied"
    assert not env.approver.requests


# --- backups ---------------------------------------------------------------------------------


def test_backups_expire_after_seven_days_and_go_with_forget(env, old):
    overwrite(env, old, "a\n", task_id="ab12cd34")
    overwrite(env, old, "b\n")  # the command line's
    later = os.path.getmtime(next((env.data / "undo" / "cli").iterdir()))
    undo.expire(env.data, now=later + 6 * 86_400)
    assert backups(env) and backups(env, "ab12cd34")
    undo.expire(env.data, now=later + 8 * 86_400)
    assert not (env.data / "undo" / "cli").exists()
    assert not (env.data / "undo" / "ab12cd34").exists()
    assert not undo.forget(env.data, "..") and env.data.is_dir()

    overwrite(env, old, "c\n", task_id="ab12cd34")
    store = TaskStore(env.data)
    store.register("ab12cd34", "t")
    assert forget_tasks(store, ["ab12cd34"]) == ["ab12cd34"]
    assert not (env.data / "undo" / "ab12cd34").exists()


def test_ghost_forget_deletes_the_backups_of_a_finished_task(env, old, monkeypatch, capsys):
    from ghost.__main__ import main

    overwrite(env, old, "a\n", task_id="ab12cd34")
    monkeypatch.setenv("GHOST_DATA_DIR", str(env.data))
    assert main(["forget", "ab12cd34"]) == 0
    assert not (env.data / "undo" / "ab12cd34").exists()
    assert "undo records" in capsys.readouterr().out
    assert main(["forget", "ab12cd34"]) == 1  # nothing left of it


# --- time to read ----------------------------------------------------------------------------


def _request(lines: int):
    return make_request("fs.write_text", RiskTier.R2, [f"| {i}" for i in range(lines)])


@pytest.mark.parametrize(("lines", "seconds"), [(40, "120"), (41, "600")])
def test_the_console_gives_a_long_prompt_longer(lines, seconds):
    out = io.StringIO()
    CliApprover(stdin=io.StringIO("y\n"), out=out, is_tty=lambda: True).ask(_request(lines))
    assert f"auto-deny in {seconds}s" in out.getvalue()


@pytest.mark.parametrize("make", ["console", "page"])
def test_a_long_prompt_with_no_answer_is_still_denied(make):
    stuck = os.pipe()
    opened: list[float] = []
    if make == "console":
        with os.fdopen(stuck[0]) as stdin:
            approver = CliApprover(
                stdin=stdin,
                out=io.StringIO(),
                is_tty=lambda: True,
                timeout=0.05,
                long_timeout=0.3,
            )
            answer = approver.ask(_request(41))
            os.close(stuck[1])
    else:
        os.close(stuck[0])
        os.close(stuck[1])
        approver = WebApprover(
            CancelToken(),
            lambda r, i, seconds: opened.append(seconds),
            lambda i, reason: None,
            timeout=0.05,
            long_timeout=0.3,
        )
        assert approver.seconds_for(_request(40)) == 0.05
        answer = approver.ask(_request(41))
        assert opened == [0.3]
    assert not answer.approved and answer.unattended and answer.reason == "timed out"


# --- the model's side ------------------------------------------------------------------------


def _agent(env, llm, **kw):
    from ghost.executor import Executor

    executor = Executor(
        env.registry,
        env.settings,
        env.audit,
        env.approver,
        agent_tools=agent_tool_names(env.registry, env.settings),
    )
    return run_task("write it", llm, executor, env.registry, out=io.StringIO(), **kw)


def test_an_answer_cut_off_inside_a_call_runs_nothing_and_says_why(env):
    path = str(env.root / "doc.txt")
    cut = reply(call("fs__write_text", {"path": path, "text": "half a doc"}))
    cut.finish_reason = "length"
    llm = FakeLLM()
    llm.script = [cut, reply(finish("failed", "too long"))]
    _agent(env, llm)
    assert not os.path.exists(path) and not env.rows() and not env.approver.requests
    sent = json.dumps(llm.seen[-1])
    assert "cut off" in sent and "shorter" in sent and "half a doc" not in sent


def test_the_agent_writes_a_long_document_and_its_text_is_then_cut_from_the_history(env):
    path = str(env.root / "doc.txt")
    text = "".join(f"line {i} of a long document\n" for i in range(1500))
    llm = FakeLLM()
    llm.script = [
        reply(call("fs__write_text", {"path": path, "text": text})),
        reply(finish("done", "written", [1])),
    ]
    result = _agent(env, llm)
    assert result.status == "done" and Path(path).read_bytes() == text.encode()
    second = json.dumps(llm.seen[-1])
    assert "arguments_removed_to_save_space" in second and "line 900 of" not in second


def test_fit_shortens_the_arguments_of_the_newest_write():
    history = History.start("s", "t")
    args = json.dumps({"path": "p", "text": "x" * 40_000})
    history.add(assistant_message("", [("c1", "fs__write_text", args)]))
    history.answer_observation("c1", "fs__write_text", Observation(ok=True, tool="x", status="ok"))
    assert history.fit([], 5_000)
    assert len(history.messages[2]["tool_calls"][0]["function"]["arguments"]) < 400


def test_the_answer_asked_for_fits_the_minute_limit():
    assert answer_room([{"role": "user", "content": "hi"}], []) == MAX_COMPLETION_TOKENS == 4096
    large = [{"role": "user", "content": "x" * 19_900}]  # a prompt of about 5,000 tokens
    room = answer_room(large, [])
    assert 2048 <= room < 4096 and room + 19_900 // 4 <= REQUEST_TOKENS
    assert answer_room([{"role": "user", "content": "x" * 100_000}], []) == 2048


# --- A167: the replacement cannot be redirected ----------------------------------------------


def _swap_for_junction(folder: Path, target: Path) -> None:
    import _winapi

    folder.rename(folder.with_name(folder.name + "_old"))
    _winapi.CreateJunction(str(target), str(folder))


def _victim(env) -> tuple[Path, Path]:
    sub = env.root / "sub"
    sub.mkdir()
    (sub / "n.txt").write_text("old")
    (env.outside / "n.txt").write_text("victim")
    return sub, sub / "n.txt"


@windows_only
def test_a_folder_cannot_be_swapped_while_the_text_is_being_replaced(env, monkeypatch):
    sub, path = _victim(env)
    real = os.replace

    def swap_then_replace(src, dst):
        if str(dst) == str(path):
            (env.outside / Path(src).name).write_bytes(Path(src).read_bytes())
            _swap_for_junction(sub, env.outside)  # Windows refuses: the temporary file is held
        return real(src, dst)

    monkeypatch.setattr(fs_mod.os, "replace", swap_then_replace)
    obs = overwrite(env, path, "new")
    assert not obs.ok and (env.outside / "n.txt").read_text() == "victim"
    assert path.read_text() == "old" and not leftovers(sub)


@windows_only
def test_a_folder_swapped_before_the_temporary_file_is_held_changes_nothing(env, monkeypatch):
    sub, path = _victim(env)
    real = fs_mod.watch_path
    planted: list[Path] = []

    def swap_then_watch(temp):
        planted.append(env.outside / Path(temp).name)
        planted[0].write_bytes(Path(temp).read_bytes())
        _swap_for_junction(sub, env.outside)
        return real(temp)

    monkeypatch.setattr(fs_mod, "watch_path", swap_then_watch)
    obs = overwrite(env, path, "new")
    assert obs.status == "denied"
    assert (env.outside / "n.txt").read_text() == "victim"
    assert planted[0].exists()  # not ours: the clean-up did not delete through the junction


def test_new_text_that_landed_elsewhere_is_never_ok(env, old, monkeypatch):
    monkeypatch.setattr(fs_mod, "_went_where_approved", lambda pin, dst: False)
    obs = overwrite(env, old, "new")
    if sys.platform != "win32":
        assert obs.ok  # no handle to ask until Phase 1c
        return
    assert obs.status == "denied" and "did not land" in obs.error


@windows_only
def test_a_folder_swapped_before_a_new_file_is_created_writes_nothing_outside(env, monkeypatch):
    sub = env.root / "sub"
    sub.mkdir()
    real_open = open

    def swap_then_open(*a, **kw):
        _swap_for_junction(sub, env.outside)
        return real_open(*a, **kw)

    monkeypatch.setattr(fs_mod, "open", swap_then_open, raising=False)
    obs = write(env, sub / "new.txt", "text")
    assert obs.status == "denied" and not list(env.outside.iterdir())


# --- A168: the written text is not kept in the history ---------------------------------------


@pytest.mark.parametrize(
    ("raw", "kept"),
    [
        ('{"path": "C:/r/a.txt", "text": "SECRET TEXT"}', '{"path": "C:/r/a.txt"}'),
        ('{"path": "C:/r/a.txt", "text": "SECRET TEXT' + "x" * 300, '{"path": "C:/r/a.txt"}'),
        ('{"path":"a","SECRET TEXT": }', '{"path": "a"}'),
        ('{"text": "SECRET TEXT", "path": "a.txt"}', None),
        ('{"text": "\\"path\\": \\"SECRET TEXT\\""}', None),
        ("SECRET TEXT, not JSON", None),
    ],
)
@pytest.mark.parametrize("status", ["ok", "denied", "invalid", "skipped"])
@pytest.mark.parametrize("tool", ["fs.write_text", "fs.overwrite_text", "fs.no_such_tool"])
def test_the_history_keeps_the_path_and_not_the_text(tool, status, raw, kept):
    action = ActionRecord(n=1, tool=tool, args=shown(raw), status=status, error=None)
    if status == "invalid":
        action.error = "invalid arguments: SECRET TEXT: Extra inputs are not permitted"
    line = _for_history(default_registry(), action)
    assert "SECRET" not in "\n".join(format_actions([line]))
    assert line.args == (f"{kept} {_NOT_KEPT}" if kept else _NOT_KEPT)


@pytest.mark.parametrize("status", ["denied", "invalid", "error", "ok"])
def test_text_given_as_a_path_is_cut_in_the_history_unless_the_file_was_written(status):  # A199
    words = " ".join(f"word{i}" for i in range(110))
    raw = json.dumps({"path": f"C:/r/{words}", "text": "x"})
    action = ActionRecord(
        n=1, tool="fs.write_text", args=shown_args("fs.write_text", raw), status=status
    )
    line = _for_history(default_registry(), action)
    assert ("word109" in line.args) == (status == "ok") and "word1" in line.args
    assert status == "ok" or len(line.args) < 250


# --- A169: an ordinary mistake is an error, not a denial --------------------------------------


def test_a_mistake_is_recorded_as_an_error_and_asks_nothing(env, old):
    assert write(env, old, "x").status == "error"
    (row,) = [r for r in env.audit.latest(10) if r["tool"] == "fs.write_text"]
    assert row["status"] == "error" and row["approved"] is None and not row["ops_hash"]
    assert row["error"].startswith("not run: ") and not env.approver.requests


# --- review round 1: A170, A171, A173, A175, A179, A180 ---------------------------------------


def test_a_large_change_is_counted_and_never_diffed(monkeypatch):  # A170
    def never(*a, **kw):
        raise AssertionError("difflib is quadratic: not for this size")

    monkeypatch.setattr(fs_mod.difflib, "unified_diff", never)
    old = "".join(f"{i % 120}\n" for i in range(280_000))
    started = time.perf_counter()
    (line,) = fs_mod._changes(old, "x\n" * 5400)
    assert time.perf_counter() - started < 2
    assert "280000 old" in line and "5400 new" in line and "5400 new line(s) are not" in line


@pytest.mark.parametrize(
    "new",
    [
        lambda n: [str(i ^ 1) for i in range(n)],  # every second line moved
        lambda n: [str(i * 7 % 100) for i in range(n)],  # a few lines repeated, none junked
    ],
)
def test_the_largest_compared_change_is_quick(new):  # A170
    n = fs_mod.MAX_DIFF_LINES
    old = "".join(f"{i % 100 if i % 2 else i}\n" for i in range(n))
    started = time.perf_counter()
    fs_mod._changes(old, "\n".join(new(n)) + "\n")
    assert time.perf_counter() - started < 3  # 0.25 s when measured; room for a slow machine


def test_the_limit_counts_the_old_side_too_and_says_order_is_not_compared(monkeypatch):
    monkeypatch.setattr(fs_mod.difflib, "unified_diff", None)  # A183: a short new text
    lines = [f"{i}\n" for i in range(fs_mod.MAX_DIFF_LINES + 1)]
    assert "too many lines" in fs_mod._changes("".join(lines), "x\n")[0]
    (line,) = fs_mod._changes("".join(lines), "".join(reversed(lines)))  # A181
    assert "0 new line(s)" in line and "order of the lines is not compared" in line


def test_the_command_line_expires_old_backups_when_it_starts_a_task(env, old):  # A171
    overwrite(env, old, "a\n")
    for file in (env.data / "undo" / "cli").iterdir():
        os.utime(file, (1_000_000, 1_000_000))
    _forget_expired(TaskStore(env.data))
    assert not (env.data / "undo" / "cli").exists()


def test_the_file_read_into_the_question_is_the_one_that_was_checked(env, old, monkeypatch):
    # A171: R5 on the read that fills the prompt and the backup
    monkeypatch.setattr(fs_mod, "final_path", lambda fd: str(env.outside / "other.txt"))
    obs = overwrite(env, old, "new")
    assert obs.status == "denied" and not env.approver.requests


def test_an_edit_after_the_last_check_of_the_approval_is_not_replaced(env, old, monkeypatch):
    real = env.audit.record

    def edit_then_record(**fields):  # after the commit check, before the tool reads
        old.write_bytes(b"my own edit\n")
        return real(**fields)

    monkeypatch.setattr(env.audit, "record", edit_then_record)
    obs = overwrite(env, old, "new\n")  # A173
    assert obs.status == "denied" and "not the version you approved" in obs.error
    assert old.read_bytes() == b"my own edit\n" and not backups(env)


def test_a_text_that_quotes_the_approved_version_line_does_not_count(env, old, monkeypatch):
    edited = b"my own edit\n"
    quote = fs_mod._old_line(edited)
    real = env.audit.record

    def edit_then_record(**fields):
        old.write_bytes(edited)
        return real(**fields)

    monkeypatch.setattr(env.audit, "record", edit_then_record)
    obs = overwrite(env, old, f"{quote}\n")  # A183: only a whole line of the question counts
    assert obs.status == "denied" and old.read_bytes() == edited


def test_forget_says_when_the_old_versions_could_not_be_deleted(env, old, monkeypatch, capsys):
    from ghost.__main__ import main

    overwrite(env, old, "a\n", task_id="ab12cd34")
    TaskStore(env.data).register("ab12cd34", "t")
    monkeypatch.setenv("GHOST_DATA_DIR", str(env.data))

    def stuck(folder):
        raise PermissionError("held open")

    monkeypatch.setattr(undo, "shred_tree", stuck)
    for _ in range(2):  # with the saved task, then as a finished one
        assert main(["forget", "ab12cd34"]) == 1  # A175
        out = capsys.readouterr()
        assert "COULD NOT delete" in out.err and "ab12cd34" in out.err
        assert "undo records of" not in out.out
    assert backups(env, "ab12cd34")


def test_real_control_characters_are_counted_in_the_question(env, old):  # A179
    write(env, env.root / "typed.txt", "\\x1b and \\u202e, written as letters")
    typed = ops(env)
    write(env, env.root / "real.txt", "\x1b and \u202e\ttab")
    assert not any("control or invisible" in line for line in typed)
    assert any(line.startswith("3 control or invisible") for line in ops(env))
    old.write_bytes(b"\x1b[0m\n")
    overwrite(env, old, "plain\n")  # only the removed line has one
    assert any(line.startswith("1 control or invisible") for line in ops(env))


def test_a_long_question_names_the_file_and_the_warning_again_at_the_end(env):  # A180
    path = env.root / "run.ps1"
    write(env, path, "x\n" * 100)
    request = env.approver.requests[-1]
    head = reminder(request)
    assert [h.split(":")[0] for h in head][0] == "WARNING" and head[1].endswith("run.ps1")
    out = io.StringIO()
    CliApprover(stdin=io.StringIO("n\n"), out=out, is_tty=lambda: True).ask(request)
    tail = out.getvalue().rsplit("| x", 1)[1]
    assert f"Again: {printable(head[0])}" in tail and f"Again: {printable(head[1])}" in tail
    write(env, env.root / "short.ps1", "x\n")
    assert reminder(env.approver.requests[-1]) == []
