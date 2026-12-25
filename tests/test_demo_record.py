"""The demo's recording format, content check and recorder (D75). Made-up data, the fake model,
no real service. The player itself is tested in `test_demo_site.py` (`-m ui`)."""

import contextlib
import copy
import json
import sys
import threading
from pathlib import Path

import demo_fixtures
import pytest
from conftest import make_env
from fake_llm import FakeLLM, call, finish, reply
from fake_mcp import World
from ui_support import TOKEN, make_launch

from ghost.api.server import make_server
from ghost.config import Settings

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "demo"))
import record  # noqa: E402


@pytest.fixture(scope="module")
def node() -> bool:
    """Whether this Node can run the page's checker (22.18 or newer)."""
    try:
        record.refused([])
    except RuntimeError:
        return False
    return True


def one(tmp_path) -> dict:
    return demo_fixtures.recordings(tmp_path)[0]


def check(data: dict, node: bool) -> list[str]:
    return record.problems(record.Recording.model_validate_json(json.dumps(data)), page_check=node)


def test_the_made_up_recordings_pass_the_content_check(tmp_path, node):
    for data in demo_fixtures.recordings(tmp_path):
        assert check(data, node) == []


def test_every_committed_recording_passes_the_content_check(node):
    # none until the real runs have been recorded; each one is checked from the day it is there
    for path in sorted(record.RECORDINGS.glob("*.json")):
        recording = record.load(path)
        assert path.name == f"task{recording.task}.json"
        assert record.problems(recording, page_check=node) == [], path.name


PLANTED = {
    "a path under C:\\Users that is not Public": [
        r"C:\Users\somebody\notes.txt",
        "c:/users/Somebody",
        r"\Users\somebody",
        "/mnt/c/Users/somebody/a",
        r"C:\Users\Public\..\somebody",
        "C:%5CUsers%5Csomebody",
        "file:///C%253A/Users/somebody",
        r'[1] fs.move {"src": "C:\\Users\\somebody\\a"}',
        "/c/Users/somebody/a",
        r"C:\Users\Publicity\a",
    ],
    "an email address": [
        "write to ottoline@bramblewick.example",
        "a%40b.example",
        "a\\u0040b.example",
        "a&#64;b.example",
        "a\uff20b.example",
        "a@b\u200b.example",
    ],
    "a key or token shape": [
        "gsk_abcdefgh12345678",
        "tvly-dev-abcdefgh12345678",
        "Authorization: Bearer abc123def456",
        "Rate limit reached in organization org_01hxmadeup0000",
        "ntn_abcdefgh12345678",
        "secret_abcdefghij1234567890",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0",
    ],
    "a Notion page or workspace address": [
        "https://www.notion.so/Meeting-0123456789abcdef0123456789abcdef",
        "https://my-team.notion.site",
        "https://app.notion.com/p/abc",
        "https://www.notion.com/x-0123456789abcdef",
        "https%3A%2F%2Fwww.notion.so%2Fx",
    ],
    "a page or database id (UUID)": [
        '{"page_id": "01234567-89ab-cdef-0123-456789abcdef"}',
        "parent 0123456789ABCDEF0123456789abcdef",
    ],
}


def test_every_rule_has_a_planted_example():
    assert set(PLANTED) == set(record.RULES)


@pytest.mark.parametrize("rule,text", [(r, t) for r, texts in PLANTED.items() for t in texts])
def test_a_planted_example_is_caught_wherever_it_is(tmp_path, rule, text):
    in_a_step = one(tmp_path)
    in_a_step["turns"][0]["events"][1]["message"]["line"] = text
    assert f"turn 1 event 1: {rule}" in check(in_a_step, False)
    in_settings = one(tmp_path)
    in_settings["status"]["settings"]["folder_notes"] = [text]
    assert f"connect: {rule}" in check(in_settings, False)


@pytest.mark.parametrize(
    "text",
    [
        r"C:\Users\Public\ghost-demo\a.txt",
        r'{"p": "C:\\Users\\Public\\ghost-demo"}',
        "https://example.com/users/somebody",
        "https://mcp.notion.com/mcp",
        "npm i @types/node",
        r"\Users\Public\ghost-demo\a..b",
        "SHA-256 " + "0123456789abcdef" * 4,
    ],
)
def test_what_is_allowed_stays_allowed(text):
    assert [name for name, hit in record.RULES.items() if hit(text)] == []


def test_the_pages_own_checker_refuses_a_broken_message(tmp_path, node):
    if not node:
        pytest.skip("Node 22.18 or newer runs the page's checker")
    data = one(tmp_path)
    del data["turns"][0]["events"][1]["message"]["line"]
    assert check(data, True) == ["turn 1 event 1: the page refuses this message"]


def test_the_format_is_strict(tmp_path):
    for change in ({"task": 5}, {"turns": []}, {"extra": 1}):
        data = {**copy.deepcopy(one(tmp_path)), **change}
        with pytest.raises(ValueError):
            record.Recording.model_validate_json(json.dumps(data))


def test_nothing_from_the_shell_or_env_file_reaches_the_recording(tmp_path, monkeypatch):
    folder = tmp_path / "ghost-demo"
    folder.mkdir()
    (tmp_path / ".env").write_text(  # the cwd of this test
        'GROQ_API_KEY=made-up-key\nGHOST_ALLOWED_ROOTS=["C:/"]\nGHOST_DESKTOP_APPS=["notepad"]\n'
        "GHOST_BROWSER=true\nGHOST_VISION=true\nGHOST_AGENT_MODEL=other\nGHOST_SANDBOX=false\n"
    )
    shell = {
        "PATH": "x",
        "GHOST_DATA_DIR": "elsewhere",
        "GHOST_BROWSER": "true",
        "GHOST_TAVILY_API_KEY": "made-up-search-key",
    }
    env = record.server_env(shell, tmp_path / "data", folder)
    assert env["PATH"] == "x" and env["GHOST_TAVILY_API_KEY"] == "made-up-search-key"
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    s = Settings()
    assert s.allowed_roots == [folder.resolve()] and s.data_dir == (tmp_path / "data").resolve()
    assert s.desktop_apps == [] and not s.browser and not s.vision and not s.memory
    assert s.sandbox and s.agent_model == Settings.model_fields["agent_model"].default
    assert s.groq_api_key.get_secret_value() == "made-up-key"  # the keys still come from there


def test_a_folder_that_holds_anything_is_left_alone(tmp_path):
    folder = tmp_path / "ghost-demo"
    record.make_folder(folder, {"a.txt": b"made up"})
    with pytest.raises(record.RecordingFailed, match="did not make"):
        record.make_folder(folder, {"b.txt": b""})
    assert [p.name for p in folder.iterdir()] == ["a.txt"]


def test_the_made_up_files_of_every_task_pass_the_content_check():
    for files, texts in record.TASKS.values():
        for value in [*texts, *(data.decode("latin-1") for data in files.values())]:
            assert [name for name, hit in record.RULES.items() if hit(value)] == [], value


def test_piped_answers_are_refused(capsys):
    assert record.main(["1"]) == 2  # pytest's stdin is no terminal
    assert "never piped" in capsys.readouterr().err


def test_an_answer_file_is_named_after_a_new_code(tmp_path, capsys, monkeypatch):
    def answer(_seconds):  # the operator writes the file the question named
        path = capsys.readouterr().out.rsplit("into ", 1)[1].strip()
        Path(path).write_text("y")

    monkeypatch.setattr(record.time, "sleep", answer)
    (tmp_path / "answer-000000.txt").write_text("y")  # written in advance: never read
    monkeypatch.setattr(record.secrets, "token_hex", lambda n: "abc123")
    assert record._file_ask(tmp_path)("a question", 120) is True
    assert (tmp_path / "answer-abc123.txt").read_text() == "y"


def test_an_answer_that_does_not_come_in_time_ends_the_run(tmp_path, monkeypatch):
    clock = iter([0.0, 1.0, 119.0, 121.0])
    monkeypatch.setattr(record.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(record.time, "sleep", lambda s: None)
    with pytest.raises(record.RecordingFailed, match="in time"):
        record._file_ask(tmp_path)("a question", 120)


def test_keys_typed_before_a_console_question_are_thrown_away(monkeypatch):
    done = []
    typed = iter(["maybe", "n"])
    monkeypatch.setattr(record, "flush_console_input", lambda: done.append("flush"))
    monkeypatch.setattr("builtins.input", lambda: (done.append("read"), next(typed))[1])
    assert record._console_ask("a question", 120) is False
    assert done == ["flush", "read", "flush", "read"]


class Socket:
    """The messages `record_turn` gets, in order."""

    def __init__(self, *messages):
        self.messages, self.sent = list(messages), []

    def send(self, data):
        self.sent.append(json.loads(data))

    def recv(self, timeout=None):
        return json.dumps(self.messages.pop(0))


ASKED = {
    "type": "approval",
    "id": "q",
    "tool": "fs.move",
    "risk": "R2",
    "source": "the AI agent",
    "lines": ["made up"],
    "reminder": [],
    "operations": 1,
    "ops_hash": "h",
    "seconds_left": 120,
}


def test_a_question_that_ran_out_is_not_saved_as_answered():
    ws = Socket(ASKED, {"type": "approval_closed", "id": "q", "reason": "timed out"})
    with pytest.raises(record.RecordingFailed, match="timed out"):
        record.record_turn(ws, "x", False, lambda q, s: True)


@pytest.mark.parametrize("outcome", ["unfinished", "cancelled"])
def test_a_run_that_broke_off_is_not_saved_and_its_report_is_shown(capsys, outcome):
    ws = Socket({"type": "result", "outcome": outcome, "report": "why it broke off"})
    with pytest.raises(record.RecordingFailed, match=outcome):
        record.record_turn(ws, "x", False, lambda q, s: True)
    assert "why it broke off" in capsys.readouterr().out


def test_a_run_ghost_stopped_after_repeated_denials_is_kept():  # task 4, if the model obeys
    end = {"type": "result", "outcome": "stopped", "report": "three denials"}
    ws = Socket(end, {"type": "status", "running": False, "settings": {"services": []}})
    events = record.record_turn(ws, "x", False, lambda q, s: True)
    assert events[0]["message"]["outcome"] == "stopped"


class Child:
    def __init__(self):
        self.killed = False

    def kill(self):
        self.killed = True

    def wait(self, seconds):
        assert self.killed


@pytest.fixture
def recorder(tmp_path, monkeypatch):
    """`main` with everything outside it replaced: no child, no service, no real folder or .env."""
    temp = tmp_path / "temp"
    temp.mkdir()
    (tmp_path / "made-up.env").write_text("GROQ_API_KEY=made-up-key-of-this-machine\n")
    monkeypatch.setattr(record.tempfile, "tempdir", str(temp))
    monkeypatch.setattr(record, "ENV_FILE", tmp_path / "made-up.env")
    monkeypatch.setattr(record, "DEMO_FOLDER", tmp_path / "ghost-demo")
    monkeypatch.setattr(record, "RECORDINGS", tmp_path / "recordings")
    monkeypatch.setattr(record.getpass, "getuser", lambda: "Perpetua")
    monkeypatch.setattr(record.socket, "gethostname", lambda: "MADE-UP-PC")
    state = {"child": Child(), "started": [], "words": "nothing private"}

    def start(env):
        state["started"].append(Path(env["GHOST_DATA_DIR"]))
        return state["child"], "http://127.0.0.1:1/", "made-up-launch-token"

    def capture(url, token, task, texts, ask):
        data = one(tmp_path)
        data["turns"][0]["events"][1]["message"]["line"] = state["words"]
        return record.Recording.model_validate_json(json.dumps(data))

    monkeypatch.setattr(record, "_start_ghost", start)
    monkeypatch.setattr(record, "capture", capture)
    state["main"] = lambda: record.main(["1", "--answer-dir", str(tmp_path)])
    state["tmp"] = tmp_path
    return state


def cleaned_up(state) -> bool:
    tmp = state["tmp"]
    return (
        state["child"].killed
        and not (tmp / "ghost-demo").exists()
        and not list((tmp / "temp").iterdir())
    )


def test_main_saves_a_clean_recording_and_removes_what_it_made(recorder, node):
    if not node:
        pytest.skip("Node 22.18 or newer runs the page's checker")
    assert recorder["main"]() == 0
    assert (recorder["tmp"] / "recordings" / "task1.json").is_file() and cleaned_up(recorder)


@pytest.mark.parametrize(
    "words,what",
    [
        ("write to a@b.example", "an email address"),
        ("This PC belongs to perpetua", "the Windows user name"),
        ("on made-up-pc", "the computer's name"),
        ("Made-Up-Key-Of-This-Machine", "an API key of this machine"),
        ("#t=made-up-launch-token", "the launch token"),
    ],
)
def test_main_saves_nothing_that_fails_the_check_and_names_no_value(
    recorder, capsys, node, words, what
):
    if not node:
        pytest.skip("Node 22.18 or newer runs the page's checker")
    recorder["words"] = words
    assert recorder["main"]() == 1
    assert not (recorder["tmp"] / "recordings").exists() and cleaned_up(recorder)
    said = capsys.readouterr().err
    assert f"turn 1 event 1: {what}" in said and words not in said


def test_the_home_folder_is_private_however_it_is_written():
    private = {"the home folder": [r"D:\made\Perpetua"]}
    recording = record.Recording.model_validate_json(
        json.dumps(
            {
                "task": 1,
                "status": {},
                "turns": [
                    {"text": "d:%5Cmade%5Cperpetua", "events": [{"at": 0, "answer": True}]},
                    {"text": r'{"p": "D:\\made\\Perpetua"}', "events": [{"at": 0, "answer": True}]},
                ],
            }
        )
    )
    assert record.problems(recording, page_check=False, private=private) == [
        "turn 1 text: the home folder",
        "turn 2 text: the home folder",
    ]


def test_main_leaves_a_folder_it_did_not_fill(recorder):
    folder = recorder["tmp"] / "ghost-demo"
    folder.mkdir()
    (folder / "theirs.txt").write_text("not ours")
    assert recorder["main"]() == 1
    assert (folder / "theirs.txt").read_text() == "not ours" and recorder["started"] == []


def test_main_stops_at_what_a_killed_run_left(recorder, capsys):
    left = recorder["tmp"] / "temp" / "ghost-demo-data-old"
    left.mkdir()
    assert recorder["main"]() == 1
    said = capsys.readouterr().err
    assert str(left) in said and "may still be running" in said
    assert left.is_dir() and recorder["started"] == []


def test_the_launch_address_is_read_and_never_printed(capsys, monkeypatch):
    options = {}

    class Proc:
        def __init__(self, args, **kw):
            options.update(kw)
            self.stderr = iter(["starting\n", "  http://127.0.0.1:5/#t=made-up-token\n"])

    monkeypatch.setattr(record.subprocess, "Popen", Proc)
    _, url, token = record._start_ghost({})
    assert (url, token) == ("http://127.0.0.1:5/", "made-up-token")
    said = capsys.readouterr()
    assert "starting" in said.err and "made-up-token" not in said.out + said.err
    flags = getattr(record.subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    assert options["creationflags"] == flags  # Ctrl+C does not reach the child


@pytest.mark.usefixtures("loopback")
def test_a_failure_after_allowing_the_sign_in_still_takes_the_access_away(tmp_path, monkeypatch):
    env = make_env(tmp_path, desktop_apps=())
    world = World()
    real = record.sign_in

    def sign_in(ws, ask):
        real(ws, ask)
        raise record.RecordingFailed("broke off after the yes")

    monkeypatch.setattr(record, "sign_in", sign_in)
    with (
        ghost_ui(env, FakeLLM(), world.services(env.data)) as url,
        pytest.raises(record.RecordingFailed, match="after the yes"),
    ):
        record.capture(url, TOKEN, 3, ["x"], lambda q, s: True)
    assert world.signin.revoked and world.services(env.data).get("notion") is None


@contextlib.contextmanager
def ghost_ui(env, llm, services=None):
    """The real server on a real loopback socket, with the fake model. Yields its address."""
    launch = make_launch(env, llm, [], [])
    server, sock, session = make_server(env.settings, launch, TOKEN, services)
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{sock.getsockname()[1]}/"
    finally:
        session.stop()
        server.should_exit = True
        thread.join(15)
        sock.close()


@pytest.mark.usefixtures("loopback")
def test_task_3_signs_in_records_the_reply_and_disconnects(tmp_path):
    env = make_env(tmp_path, desktop_apps=())
    llm = FakeLLM(reply(finish("done", "one")), reply(finish("done", "two")))
    world = World()  # made-up Notion
    asked = []
    with ghost_ui(env, llm, world.services(env.data)) as url:
        recording = record.capture(
            url, TOKEN, 3, ["first", "again"], lambda q, seconds: not asked.append(q)
        )
    # Ghost's own ids and fingerprints are not taken for page ids
    assert not [p for p in record.problems(recording, page_check=False) if "UUID" in p]
    assert len(asked) == 1 and "mcp.notion.com" in asked[0]
    notion = next(s for s in recording.status["settings"]["services"] if s["id"] == "notion")
    assert notion["connected"] and notion["tools"]
    assert {t["description"] for t in notion["tools"]} == {record.LEFT_OUT}
    assert [t.text for t in recording.turns] == ["first", "again"]
    assert "first" in llm.seen[-1][1]["content"]  # the second was sent as a reply
    assert world.signin.revoked and world.services(env.data).get("notion") is None
    saved = recording.model_dump_json()
    assert not [secret for secret in world.signin.issued if secret in saved]


@pytest.mark.usefixtures("loopback")
@pytest.mark.parametrize("yes", [True, False])
def test_the_recorder_keeps_the_messages_and_answers_only_as_told(tmp_path, yes):
    env = make_env(tmp_path, desktop_apps=())
    (env.root / "a.txt").write_text("made up")
    move = {"src": str(env.root / "a.txt"), "dst": str(env.root / "b.txt")}
    end = finish("done", "ok", [1]) if yes else finish("failed", "you said no")
    llm = FakeLLM(reply(call("fs__move", move)), reply(end))
    asked = []

    def ask(text, seconds):
        assert 0 < seconds <= 600
        assert not (env.root / "b.txt").exists()  # nothing happens before the answer
        asked.append(text)
        return yes

    with ghost_ui(env, llm) as url:
        recording = record.capture(url, TOKEN, 1, ["move a.txt to b.txt"], ask)
    assert len(asked) == 1 and "fs.move" in asked[0] and "a.txt" in asked[0]
    assert (env.root / "b.txt").exists() is yes
    events = recording.turns[0].events
    kinds = [e.message["type"] if hasattr(e, "message") else e.answer for e in events]
    i = kinds.index("approval")
    assert kinds[i : i + 3] == ["approval", yes, "approval_closed"]
    assert kinds[-2:] == ["result", "status"]
    assert TOKEN not in recording.model_dump_json()
