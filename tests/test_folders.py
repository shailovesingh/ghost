"""The owner's folders (Phase 9a, D64): what can be added, what can never be, what a damaged file
means, the console command, the page's messages, and that no tool and no model can do it.

Every folder here is made up inside tmp_path, and the user profile is a made-up one too."""

import io
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest
from conftest import make_env
from fake_llm import FakeLLM, finish, reply
from ui_support import make_launch, make_ui, wait_until_idle

from ghost import folders
from ghost.__main__ import main
from ghost.agent.messages import agent_tool_names
from ghost.api.messages import summarize
from ghost.api.session import UiSession
from ghost.executor import Executor
from ghost.security import paths as paths_mod
from ghost.security.approval import ApprovalResult, CliApprover
from ghost.storage import AuditLog

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows folders")


@pytest.fixture(autouse=True)
def home(monkeypatch, tmp_path) -> Path:
    """A made-up profile: tmp_path is inside the real AppData, which may never be added."""
    home = tmp_path / "home"
    (home / "AppData" / "Local").mkdir(parents=True)
    (home / "AppData" / "Roaming").mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(home / "AppData" / "Local"))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    return home


@pytest.fixture
def extra(tmp_path) -> Path:
    path = tmp_path / "extra"
    path.mkdir()
    return path.resolve()


def stored(env, *entries) -> None:
    env.data.mkdir(exist_ok=True)
    (env.data / folders.FILE).write_text(json.dumps({"folders": [str(e) for e in entries]}))


def used(env) -> list[Path]:
    return [path for path, _ in folders.effective(env.settings)[0]]


def audit_rows(env) -> list[tuple]:
    return [
        (r["caller"], r["tool"], r["status"], r["task_id"], r["risk"])
        for r in env.all_rows()
        if r["tool"].startswith("folders.")
    ]


# --- add, remove, effect ---------------------------------------------------------------------


def test_an_added_folder_counts_for_the_next_executor_without_a_restart(env, extra):
    assert env.run("fs.list_dir", {"path": str(extra)}).status == "denied"
    folders.add(env.settings, str(extra), env.audit, caller="cli")
    assert folders.effective(env.settings)[0] == [(env.root, "env"), (extra, "added")]
    # the running executor keeps the folders it started with; the next one has the new one
    assert env.run("fs.list_dir", {"path": str(extra)}).status == "denied"
    later = Executor(env.registry, env.settings, env.audit, env.approver)
    assert later.execute("fs.list_dir", {"path": str(extra)}, caller="test").ok
    folders.remove(env.settings, str(extra), env.audit, caller="ui")
    assert used(env) == [env.root]
    assert audit_rows(env) == [
        ("cli", "folders.add", "ok", None, None),
        ("ui", "folders.remove", "ok", None, None),
    ]
    assert not list(env.data.glob("*.tmp"))


def test_a_folder_that_is_gone_is_skipped_reported_and_can_be_removed(env, extra):
    folders.add(env.settings, str(extra), env.audit, caller="cli")
    extra.rmdir()
    roots, notes = folders.effective(env.settings)
    assert [p for p, _ in roots] == [env.root] and "not used" in notes[0]
    folders.remove(env.settings, str(extra), env.audit, caller="cli")
    assert folders.effective(env.settings)[1] == []


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        '{"folders": "C:/"}',
        '{"folders": [1]}',
        '{"folders": [], "more": 1}',
        json.dumps({"folders": ["x"] * 21}),
    ],
)
def test_a_damaged_file_means_no_added_folder_and_a_warning(env, content):
    env.data.mkdir(exist_ok=True)
    (env.data / folders.FILE).write_text(content)
    roots, notes = folders.effective(env.settings)
    assert [p for p, _ in roots] == [env.root] and "damaged" in notes[0]
    assert Executor(env.registry, env.settings, env.audit, env.approver).roots == (env.root,)


def test_remove_says_why_not(env, extra):
    with pytest.raises(folders.FolderError, match="GHOST_ALLOWED_ROOTS"):
        folders.remove(env.settings, str(env.root), env.audit, caller="cli")
    with pytest.raises(folders.FolderError, match="not in the list"):
        folders.remove(env.settings, str(extra), env.audit, caller="cli")


def test_twenty_folders_and_no_more_and_none_twice(env, tmp_path):
    for i in range(20):
        (tmp_path / f"f{i}").mkdir()
        folders.add(env.settings, str(tmp_path / f"f{i}"), env.audit, caller="cli")
    (tmp_path / "f20").mkdir()
    with pytest.raises(folders.FolderError, match="at most 20"):
        folders.resolve_new(env.settings, str(tmp_path / "f20"))
    with pytest.raises(folders.FolderError, match="already allowed"):
        folders.resolve_new(env.settings, str(tmp_path / "f0"))


# --- what can never be added -----------------------------------------------------------------


def refused(env, raw) -> str:
    with pytest.raises(folders.FolderError) as e:
        folders.resolve_new(env.settings, str(raw))
    return str(e.value)


def test_the_profile_its_parents_appdata_and_ghost_are_refused(env, home, tmp_path):
    (home / "AppData" / "Local" / "Programs").mkdir()
    assert "profile" in refused(env, home)
    assert "profile" in refused(env, tmp_path)  # a parent of the profile
    assert "whole drive" in refused(env, Path(env.root.anchor))
    for inside in (home / "AppData", home / "AppData" / "Local" / "Programs"):
        assert "system or program data" in refused(env, inside)
    env.data.mkdir(exist_ok=True)
    (env.data / "tasks").mkdir(exist_ok=True)
    for ghost_dir in (env.data, env.data / "tasks", paths_mod.project_dir()):
        assert "Ghost's own" in refused(env, ghost_dir)


def test_credential_folders_are_refused(env, home):
    for name in (".ssh", ".aws/x", ".config/gh"):
        (home / name).mkdir(parents=True)
        assert "passwords or keys" in refused(env, home / name)


@windows_only
def test_windows_and_program_folders_are_refused(env):
    for name in ("SystemRoot", "ProgramFiles", "ProgramData"):
        root = Path(os.environ[name])
        assert "system or program data" in refused(env, root)
    assert "system or program data" in refused(env, Path(os.environ["SYSTEMROOT"]) / "System32")


@pytest.mark.parametrize(
    "raw",
    [
        r"\\server\share",
        r"\\?\C:\Users",
        r"\\.\C:",
        "C:/PROGRA~1",
        "C:/x:stream",
        "relative/folder",
        "C:/a/../b",
        "",
    ],
)
def test_forms_of_a_path_that_are_refused(env, raw):
    refused(env, raw)


def test_a_file_and_a_missing_folder_are_refused(env, extra):
    (extra / "f.txt").write_text("x")
    assert "not an existing folder" in refused(env, extra / "f.txt")
    assert "not an existing folder" in refused(env, extra / "none")


@windows_only
def test_a_junction_is_judged_by_where_it_really_leads(env, home, extra, tmp_path):
    import _winapi

    link = tmp_path / "innocent"
    _winapi.CreateJunction(str(home / "AppData"), str(link))
    try:
        assert "system or program data" in refused(env, link)
        # hand-written into the file: still judged, and never followed
        stored(env, link)
        assert used(env) == [env.root]
    finally:
        os.rmdir(link)
    # a folder that was fine and is later swapped for a link to another (allowed) one: not used
    other = tmp_path / "other"
    other.mkdir()
    folders.add(env.settings, str(extra), env.audit, caller="cli")
    extra.rmdir()
    _winapi.CreateJunction(str(other), str(extra))
    try:
        roots, notes = folders.effective(env.settings)
        assert [p for p, _ in roots] == [env.root] and "link" in notes[-1]
    finally:
        os.rmdir(extra)


def test_a_hand_edited_file_cannot_give_more_than_the_commands_can(env, home):
    env.data.mkdir(exist_ok=True)
    stored(env, home, env.data, Path(env.root.anchor))
    roots, notes = folders.effective(env.settings)
    assert [p for p, _ in roots] == [env.root] and len(notes) == 3


@windows_only
def test_the_known_folders_are_looked_up_where_windows_says(monkeypatch, env, extra):
    from ghost.platform import known_folder

    for name in ("downloads", "documents", "desktop"):
        assert known_folder(name).is_absolute()  # the real answer, read only
    monkeypatch.setattr(folders, "known_folder", lambda name: extra)
    assert folders.resolve_new(env.settings, "Downloads") == extra


def test_without_known_folders_the_quick_names_are_refused_and_not_offered(env, monkeypatch):
    from ghost.api import messages

    def none(name):
        raise NotImplementedError("Windows only")

    monkeypatch.setattr(folders, "known_folder", none)
    monkeypatch.setattr(messages, "known_folder", none)
    assert "Windows only" in refused(env, "downloads")
    assert summarize(env.settings).quick_folders == []


# --- the console -----------------------------------------------------------------------------


@pytest.fixture
def cli(monkeypatch, tmp_path, extra):
    """`ghost folders` with a made-up console that answers `answer[0]`."""
    env = make_env(tmp_path)
    monkeypatch.setenv("GHOST_DATA_DIR", str(env.data))
    monkeypatch.setenv("GHOST_ALLOWED_ROOTS", json.dumps([str(env.root)]))
    answer = ["y\n"]
    monkeypatch.setattr(
        "ghost.__main__.CliApprover",
        lambda **kw: CliApprover(stdin=io.StringIO(answer[0]), is_tty=lambda: True),
    )
    return env, answer


def test_cli_add_list_and_remove(cli, extra, capsys):
    env, answer = cli
    answer[0] = "n\n"
    assert main(["folders", "add", str(extra)]) == 3 and used(env) == [env.root]
    answer[0] = "y\n"
    assert main(["folders", "add", str(extra)]) == 0
    assert f"let Ghost use the folder {extra}" in capsys.readouterr().err
    assert main(["folders"]) == 0
    out = capsys.readouterr().out
    assert f"{env.root}  (GHOST_ALLOWED_ROOTS (.env))" in out
    assert f"{extra}  (added by you)" in out
    assert main(["info", "--json"]) == 0
    assert str(extra) in json.loads(capsys.readouterr().out)["config"]["allowed_roots"]
    assert main(["folders", "remove", str(extra)]) == 0 and used(env) == [env.root]
    assert main(["folders", "remove", str(env.root)]) == 1
    assert [r[1] for r in audit_rows(env)] == ["folders.add", "folders.remove"]


def test_cli_add_needs_a_real_console(tmp_path, extra, monkeypatch):
    env = make_env(tmp_path)
    monkeypatch.setenv("GHOST_DATA_DIR", str(env.data))
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    assert main(["folders", "add", str(extra)]) == 3
    assert folders.read(env.data) == ([], None)


# --- the page --------------------------------------------------------------------------------


def page_session(tmp_path, llm=None, launch=None):
    """A UI session that has the settings (so it can change folders), and what it sent."""
    env = make_env(tmp_path, desktop_apps=())
    launch = launch or make_launch(env, llm or FakeLLM(), [], [])
    session = UiSession(summarize(env.settings), launch, settings=env.settings)

    class Page:
        sent: list = []

        def send(self, msg):
            self.sent.append(msg.model_dump())

        def close(self, code):
            pass

    page = Page()
    page.sent = []
    session.attach(page)
    return env, session, page


def send(session, page, **msg):
    from ghost.api.messages import parse_from_page

    page.sent.clear()
    session.handle(page, parse_from_page(json.dumps(msg)))
    return page.sent


def test_the_page_adds_a_folder_in_two_steps_with_an_id_that_works_once(tmp_path, extra):
    env, session, page = page_session(tmp_path)
    (pending,) = send(session, page, type="folder_add", path=str(extra))
    assert pending["type"] == "folder_pending" and pending["path"] == str(extra)
    assert used(env) == [env.root]  # nothing yet
    (notice,) = send(session, page, type="folder_confirm", id="0" * 16)
    assert notice["type"] == "notice" and used(env) == [env.root]
    # the wrong id also used up the pending one
    (notice,) = send(session, page, type="folder_confirm", id=pending["id"])
    assert notice["type"] == "notice" and used(env) == [env.root]

    (pending,) = send(session, page, type="folder_add", path=str(extra))
    (status,) = send(session, page, type="folder_confirm", id=pending["id"])
    assert status["type"] == "status" and used(env) == [env.root, extra]
    assert {"path": str(extra), "source": "added"} in status["settings"]["folders"]
    assert str(extra) in status["settings"]["allowed_roots"]
    (notice,) = send(session, page, type="folder_confirm", id=pending["id"])
    assert notice["type"] == "notice"

    (status,) = send(session, page, type="folder_remove", path=str(extra))
    assert status["type"] == "status" and used(env) == [env.root]
    (notice,) = send(session, page, type="folder_remove", path=str(env.root))
    assert "GHOST_ALLOWED_ROOTS" in notice["text"] and used(env) == [env.root]
    assert [r[:2] for r in audit_rows(env)] == [("ui", "folders.add"), ("ui", "folders.remove")]


def test_the_page_is_told_why_a_folder_is_refused(tmp_path, home):
    env, session, page = page_session(tmp_path)
    (notice,) = send(session, page, type="folder_add", path=str(home))
    assert notice["type"] == "notice" and "profile" in notice["text"]


def test_folders_cannot_change_while_a_task_runs(tmp_path, extra):
    import threading

    release = threading.Event()

    def launch(task, cancel, approver, out):
        release.wait(10)

    env, session, page = page_session(tmp_path, launch=launch)
    (pending,) = send(session, page, type="folder_add", path=str(extra))
    send(session, page, type="start", task="t")
    for msg in (
        {"type": "folder_add", "path": str(extra)},
        {"type": "folder_confirm", "id": pending["id"]},
        {"type": "folder_remove", "path": str(extra)},
    ):
        (notice,) = send(session, page, **msg)
        assert "task is running" in notice["text"]
    release.set()
    wait_until_idle(session)
    assert used(env) == [env.root]


@pytest.mark.parametrize(
    "msg",
    [
        {"type": "folder_add"},
        {"type": "folder_add", "path": ""},
        {"type": "folder_add", "path": "x" * 1025},
        {"type": "folder_add", "path": "C:/x", "confirmed": True},
        {"type": "folder_confirm", "id": 1},
    ],
)
@pytest.mark.usefixtures("loopback")
def test_an_invalid_folder_message_closes_the_connection(tmp_path, msg):
    from starlette.websockets import WebSocketDisconnect

    ui = make_ui(tmp_path, FakeLLM())
    with ui.connect() as sock:
        sock.until("status")
        sock.send(msg)
        with pytest.raises(WebSocketDisconnect) as closed:
            sock.until("notice")
        assert closed.value.code == 1008


# --- the model can never do it ---------------------------------------------------------------


def test_no_tool_changes_the_folders(env, extra):
    names = [t.name for t in env.registry.all()]
    assert not [n for n in names if "folder" in n]
    tools = Path(folders.__file__).parent / "tools"
    importers = [
        p.name
        for p in tools.rglob("*.py")
        if "ghost.folders" in p.read_text("utf-8") or "import folders" in p.read_text("utf-8")
    ]
    assert importers == []
    # even with the data folder inside an allowed root, no tool reaches the file
    settings = env.settings.model_copy(update={"data_dir": env.root / "data"})
    executor = Executor(
        env.registry,
        settings,
        AuditLog(settings.data_dir / "ghost.db"),
        env.approver,
        agent_tools=agent_tool_names(env.registry, settings),
    )
    target = str(settings.data_dir / folders.FILE)
    (env.root / "mine.json").write_text(json.dumps({"folders": [str(extra)]}))
    for tool, args in (
        ("fs.write_text", {"path": target, "text": "{}"}),
        ("fs.overwrite_text", {"path": target, "text": "{}"}),
        ("fs.move", {"src": str(env.root / "mine.json"), "dst": target}),
        ("folders.add", {"path": str(extra)}),
    ):
        assert executor.execute(tool, args, caller="agent").status == "denied", tool
    assert not (settings.data_dir / folders.FILE).exists()


def test_the_prompt_names_the_added_folder(env, extra):
    from ghost.agent.graph import run_task

    stored(env, extra)
    llm = FakeLLM(reply(finish("done", "ok")))
    executor = Executor(env.registry, env.settings, env.audit, env.approver)
    run_task("t", llm, executor, env.registry, out=io.StringIO())
    assert str(extra) in llm.seen[0][0]["content"]


# --- review round 1: A171, A174, A176, A177, A178 ---------------------------------------------


def test_a_drive_that_leads_to_a_share_is_refused(env, extra, monkeypatch):  # A171
    real = os.path.realpath
    monkeypatch.setattr(
        folders.os.path,
        "realpath",
        lambda p, *a, **kw: r"\\server\share" if str(p) == str(extra) else real(p, *a, **kw),
    )
    assert "UNC" in refused(env, extra) or "network" in refused(env, extra)


def test_without_an_audit_log_nothing_is_changed(env, extra, monkeypatch):  # A171
    def broken(**fields):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(env.audit, "record", broken)
    with pytest.raises(folders.FolderError, match="audit log is unavailable"):
        folders.add(env.settings, str(extra), env.audit, caller="cli")
    assert folders.read(env.data) == ([], None)


@windows_only
def test_the_console_adds_the_folder_it_showed_or_nothing(cli, extra, tmp_path, monkeypatch):
    import _winapi

    env, _ = cli
    other = tmp_path / "other"
    other.mkdir()

    class SwapsThenSaysYes:
        def ask(self, request):  # while the question is open
            extra.rmdir()
            _winapi.CreateJunction(str(other), str(extra))
            return ApprovalResult(True, request.ops_hash)

    monkeypatch.setattr("ghost.__main__.CliApprover", SwapsThenSaysYes)
    assert main(["folders", "add", str(extra)]) == 1  # A174
    assert folders.read(env.data) == ([], None)


@windows_only
def test_the_page_adds_the_folder_it_showed_or_nothing(tmp_path, extra):  # A171, A174
    import _winapi

    env, session, page = page_session(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    (pending,) = send(session, page, type="folder_add", path=str(extra))
    extra.rmdir()
    _winapi.CreateJunction(str(other), str(extra))
    notice = send(session, page, type="folder_confirm", id=pending["id"])[0]
    assert notice["type"] == "notice" and "changed" in notice["text"]
    assert folders.read(env.data) == ([], None)


def test_a_damaged_list_is_never_written_over(env, extra):  # A176
    stored(env, extra)
    damaged = (env.data / folders.FILE).read_bytes() + b"}"
    (env.data / folders.FILE).write_bytes(damaged)
    for change in (folders.add, folders.remove):
        with pytest.raises(folders.FolderError, match="damaged"):
            change(env.settings, str(extra), env.audit, caller="cli")
    assert (env.data / folders.FILE).read_bytes() == damaged


def test_a_database_error_reaches_the_page_and_keeps_it(tmp_path, extra, monkeypatch):  # A177
    env, session, page = page_session(tmp_path)
    (pending,) = send(session, page, type="folder_add", path=str(extra))

    def broken(*a, **kw):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr("ghost.api.session.AuditLog", broken)
    notice, status = send(session, page, type="folder_confirm", id=pending["id"])
    assert notice["type"] == "notice" and "could not be changed" in notice["text"]
    assert status["type"] == "status" and folders.read(env.data) == ([], None)


@pytest.mark.parametrize(
    ("where", "why"),
    [
        ("../someone/AppData", "AppData"),
        ("../someone/AppData/Roaming/Start Menu", "AppData"),
        (".claude", "dot"),
        (".config/anything", "dot"),
    ],
)
def test_more_places_that_are_never_added(env, home, where, why):  # A178
    folder = home / where
    folder.mkdir(parents=True, exist_ok=True)
    assert why in refused(env, folder.resolve())


@pytest.mark.parametrize("name", ["$Recycle.Bin", "System Volume Information", "Recovery"])
def test_the_system_folders_at_the_top_of_a_drive_are_refused(env, name):  # A178
    anchor = Path(env.root.anchor)
    assert "system folder" in (folders._refusal(anchor / name / "x", env.data) or "")
    assert folders._refusal(anchor / "made-up" / name, env.data) is None


# --- A203: a request that names a place outside the folders is not started -----------------------

MADE_UP = [r"C:\Users\Public\ghost", r"D:\My Docs"]


@pytest.mark.parametrize(
    ("task", "outside"),
    [
        (r"Write a.txt in C:\Users\Public\ghost-9b.", r"C:\Users\Public\ghost-9b"),
        (r"list C:\Users\Public", r"C:\Users\Public"),
        (r"read 'E:\other place\a.txt' now", r"E:\other place\a.txt"),
        (r"move C:\Users\Public\ghost\a.txt to c:/users/x/a.txt", "c:/users/x/a.txt"),
        (r"list C:\Users\Public\ghost.old", r"C:\Users\Public\ghost.old"),
        (r"write in C:\Users\Public\ghost.", None),
        ("write in c:/users/PUBLIC/ghost/sub/a.txt, please", None),
        (r"write in C:\\Users\\Public\\ghost", None),
        (r"sort D:\My Docs\letters by date", None),
        (r'sort "D:\My Docs"', None),
        ("open https://example.com/a and note: b/c", None),
        ("write a poem", None),
    ],
)
def test_a_place_outside_the_folders_is_found_in_the_request(task, outside):
    assert folders.named_outside(task, MADE_UP) == outside


@windows_only
def test_a_folder_named_through_a_link_is_known(tmp_path):
    import _winapi

    real, link = tmp_path / "real", tmp_path / "link"
    real.mkdir()
    _winapi.CreateJunction(str(real), str(link))
    assert folders.named_outside(f"list {link}", [str(real.resolve())]) is None


@pytest.mark.usefixtures("loopback")
def test_the_page_does_not_start_such_a_task_and_can_try_again(tmp_path):
    ui = make_ui(tmp_path, FakeLLM(reply(finish("done", "ok"))))
    with ui.connect() as sock:
        sock.until("status")
        sock.send({"type": "start", "task": r"write a.txt in Q:\made-up"})
        text = sock.until("notice")["text"]
        assert r"Q:\made-up is not in one of your folders" in text and "Settings" in text
        assert sock.until("status")["running"] is False
        assert ui.launched == []
        sock.send({"type": "start", "task": f"write a.txt in {ui.env.root}"})
        assert sock.until("result")["outcome"] == "done"
    assert len(ui.launched) == 1
