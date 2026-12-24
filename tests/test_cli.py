import json
from pathlib import Path

import pytest

from ghost.__main__ import main
from ghost.config import get_settings
from ghost.security.paths import PathDenied, PathNotFound
from ghost.storage import AuditLog
from ghost.tools.base import FsPath, RiskTier, Tool, ToolArgs, ToolRegistry

FAKE_KEY = "gsk_testsecret1234567890"


def test_info_json(capsys):
    assert main(["info", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert {"ghost_version", "system", "config"} <= report.keys()
    assert report["system"]["platform"]["os"] in {"windows", "linux", "macos", "other"}
    assert report["config"]["groq_api_key"] == "not set"


def test_info_never_prints_api_key(monkeypatch, capsys):
    monkeypatch.setenv("GROQ_API_KEY", FAKE_KEY)
    monkeypatch.setenv("GHOST_LOG_LEVEL", "DEBUG")
    assert main(["info", "--json"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["config"]["groq_api_key"] == "set"
    assert FAKE_KEY not in out + err


def test_info_text(capsys):
    assert main(["info"]) == 0
    assert "Ghost" in capsys.readouterr().out


def test_invalid_config_exits_cleanly(monkeypatch, capsys):
    monkeypatch.setenv("GHOST_LOG_LEVEL", "nonsense")
    assert main(["info"]) == 2
    assert "log_level" in capsys.readouterr().err


# --- Phase 1a commands ------------------------------------------------------------------


def _configure(monkeypatch, tmp_path):
    root = (tmp_path / "root").resolve()
    root.mkdir()
    monkeypatch.setenv("GHOST_ALLOWED_ROOTS", json.dumps([str(root)]))
    monkeypatch.setenv("GHOST_DATA_DIR", str(tmp_path / "data"))
    return root


def test_tools_lists_tiers(capsys):
    assert main(["tools"]) == 0
    out = capsys.readouterr().out
    assert "fs.move" in out and "R2" in out and "sys.info" in out


def test_run_tool_without_a_terminal_denies_mutations(monkeypatch, tmp_path, capsys):
    root = _configure(monkeypatch, tmp_path)
    args = json.dumps({"path": str(root / "new")})
    assert main(["run-tool", "fs.make_dir", args]) == 3  # stdin is not a TTY under pytest
    out, err = capsys.readouterr()
    assert json.loads(out)["status"] == "denied" and "terminal" in out
    assert not (root / "new").exists()
    assert main(["audit"]) == 0
    assert "fs.make_dir" in capsys.readouterr().out


def test_run_tool_read_only_works_and_is_audited(monkeypatch, tmp_path, capsys):
    root = _configure(monkeypatch, tmp_path)
    (root / "a.txt").write_text("hi")
    assert main(["run-tool", "fs.list_dir", json.dumps({"path": str(root)})]) == 0
    obs = json.loads(capsys.readouterr().out)
    assert obs["ok"] and obs["data"]["entries"][0]["name"] == "a.txt" and obs["audit_id"] == 1


def test_run_tool_exit_codes(monkeypatch, tmp_path, capsys):
    root = _configure(monkeypatch, tmp_path)
    missing = json.dumps({"path": str(root / "nope")})
    assert main(["run-tool", "fs.read_text", missing]) == 1  # tool error
    assert main(["run-tool", "fs.list_dir", "{bad json"]) == 1  # invalid
    assert main(["run-tool", "fs.list_dir", json.dumps({"path": str(tmp_path)})]) == 3  # denied
    assert main(["run-tool", "nope.tool", "{}"]) == 3  # unknown tool
    capsys.readouterr()


def test_run_tool_invalid_config_exits_2(monkeypatch, tmp_path):
    monkeypatch.setenv("GHOST_ALLOWED_ROOTS", json.dumps([str(tmp_path / "missing")]))
    assert main(["run-tool", "fs.list_dir", "{}"]) == 2


@pytest.mark.parametrize(("exc", "code"), [(PathDenied("changed"), 3), (PathNotFound("gone"), 1)])
def test_run_tool_exit_code_for_path_exceptions_inside_a_tool(monkeypatch, tmp_path, exc, code):
    root = _configure(monkeypatch, tmp_path)

    class Args(ToolArgs):
        path: FsPath.read

    def run(args, ctx):
        raise exc

    registry = ToolRegistry()
    registry.register(Tool("t.raises", "d", Args, RiskTier.R0, run))
    monkeypatch.setattr("ghost.__main__.default_registry", lambda: registry)
    assert main(["run-tool", "t.raises", json.dumps({"path": str(root)})]) == code
    rows = AuditLog(tmp_path / "data" / "ghost.db").latest(10)
    assert [r["status"] for r in rows] == ["denied" if code == 3 else "error"]


def test_tools_lists_the_desktop_tools(capsys):
    assert main(["tools"]) == 0
    out = capsys.readouterr().out
    assert "desktop.type_text" in out and "desktop.screenshot" in out and "R1" in out


def test_run_tool_desktop_on_a_platform_without_an_adapter(monkeypatch, tmp_path, capsys):
    from ghost.tools.desktop.unsupported import UnsupportedAdapter

    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr("ghost.executor.get_adapter", lambda: UnsupportedAdapter("no session"))
    assert main(["run-tool", "desktop.screen_info", "{}"]) == 1
    obs = json.loads(capsys.readouterr().out)
    assert obs["error"] == "desktop tools need Phase 1c on this platform: no session"
    assert main(["run-tool", "desktop.ui_tree", json.dumps({"window": "w:1"})]) == 3
    capsys.readouterr()


# --- Phase 3: `ghost do` and `ghost llm-check` (with a scripted model) -------------------------

from fake_llm import FakeLLM, call, finish, reply  # noqa: E402


class _Model(FakeLLM):
    model = "fake/model"


def _use(monkeypatch, *script):
    llm = _Model(*script)
    monkeypatch.setattr("ghost.__main__._make_llm", lambda settings: llm)
    return llm


def test_do_runs_a_read_only_task_and_prints_the_model_summary_and_ghosts_record(
    monkeypatch, tmp_path, capsys
):
    root = _configure(monkeypatch, tmp_path)
    (root / "a.pdf").write_text("x")
    _use(
        monkeypatch,
        reply(call("fs__find_files", {"root": str(root), "pattern": "*.pdf"})),
        reply(finish("done", "found a.pdf", [1])),
    )
    assert main(["do", "find pdfs"]) == 0
    out = capsys.readouterr().out
    assert "Result: DONE" in out and "found a.pdf" in out and "fs.find_files" in out
    assert "Ghost's record" in out
    assert main(["audit"]) == 0
    assert "agent" in capsys.readouterr().out  # the call is in the audit log as the agent's


def test_do_without_a_terminal_cannot_get_approvals_so_it_stops_with_exit_3(
    monkeypatch, tmp_path, capsys
):
    root = _configure(monkeypatch, tmp_path)
    _use(monkeypatch, reply(call("fs__make_dir", {"path": str(root / "new")})))
    assert main(["do", "make a folder"]) == 3  # no console: nobody can approve
    assert not (root / "new").exists()
    assert "STOPPED" in capsys.readouterr().out


def test_do_does_not_start_when_the_request_names_a_place_outside_the_folders(
    monkeypatch, tmp_path, capsys
):  # A203
    _configure(monkeypatch, tmp_path)
    llm = _use(monkeypatch, reply(finish("done", "x")))
    assert main(["do", r"write a.txt in Q:\made-up"]) == 2
    err = capsys.readouterr().err
    assert r"Q:\made-up is not in one of your folders" in err and "ghost folders add" in err
    assert llm.seen == []


def test_do_exit_code_is_1_for_a_failed_task(monkeypatch, tmp_path, capsys):
    _configure(monkeypatch, tmp_path)
    _use(monkeypatch, reply(finish("failed", "could not")))
    assert main(["do", "x"]) == 1
    capsys.readouterr()


def test_do_needs_allowed_roots_and_a_key(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("GHOST_DATA_DIR", str(tmp_path / "data"))
    assert main(["do", "x"]) == 2 and "GHOST_ALLOWED_ROOTS" in capsys.readouterr().err
    _configure(monkeypatch, tmp_path)
    get_settings.cache_clear()
    assert main(["do", "x"]) == 2  # no key: the real _make_llm refuses
    assert "GROQ_API_KEY" in capsys.readouterr().err


def test_do_with_a_deny_listed_app_in_the_allow_list_fails_at_startup(
    monkeypatch, tmp_path, capsys
):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("GHOST_DESKTOP_APPS", '["cmd"]')
    assert main(["do", "x"]) == 2
    assert "deny list" in capsys.readouterr().err


def test_ghost_info_does_not_import_the_sdk():
    import subprocess
    import sys

    code = (
        "import sys; from ghost.__main__ import main; main(['info', '--json']);"
        " print('openai' in sys.modules, file=sys.stderr)"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert done.stderr.strip().endswith("False"), done.stderr


def test_llm_check_passes_and_fails_with_exit_codes(monkeypatch, capsys):
    _use(
        monkeypatch,
        reply(call("fs__move_batch", {"moves": [{"src": "C:/s/a", "dst": "C:/s/b"}]}, id="x")),
        reply(text="ok"),
    )
    assert main(["llm-check"]) == 0
    assert "llm-check: passed" in capsys.readouterr().out
    _use(monkeypatch, reply(text="no tool call"))
    assert main(["llm-check"]) == 1
    assert "FAILED" in capsys.readouterr().out


def test_llm_check_without_a_key_is_a_configuration_error(capsys):
    assert main(["llm-check"]) == 2
    assert "GROQ_API_KEY" in capsys.readouterr().err


# --- review round 1: names a console or a pipe cannot carry (A19) ---------------------------


def _cp1252_pipe():
    import io

    raw = io.BytesIO()
    return raw, io.TextIOWrapper(raw, encoding="cp1252", errors="strict")


def test_do_prints_names_with_surrogates_and_foreign_letters_to_a_cp1252_pipe(
    monkeypatch, tmp_path
):
    root = _configure(monkeypatch, tmp_path)
    try:
        (root / "bad\ud800.txt").write_text("x")
    except (OSError, UnicodeError):
        pytest.skip("this file system cannot hold a lone surrogate in a name")
    (root / "\u6587\u4ef6.txt").write_text("x")  # not in cp1252
    _use(
        monkeypatch,
        reply(call("fs__list_dir", {"path": str(root)})),
        reply(call("fs__\ud800\u6587", {})),
        reply(finish("done", "found \u6587\u4ef6", [1])),
    )
    out_raw, out = _cp1252_pipe()
    err_raw, err = _cp1252_pipe()
    monkeypatch.setattr("sys.stdout", out)
    monkeypatch.setattr("sys.stderr", err)
    code = main(["do", "list it"])
    out.flush()
    text = out_raw.getvalue().decode("cp1252")
    assert code == 0, text  # no UnicodeEncodeError anywhere
    assert "Result: DONE" in text and "\\ud800" in text


def test_the_approval_prompt_shows_a_surrogate_name_as_an_escape_on_a_cp1252_stream():
    import io

    from ghost.security.approval import CliApprover, make_request
    from ghost.tools.base import RiskTier

    raw, err = _cp1252_pipe()
    request = make_request("fs.move", RiskTier.R2, ["move a\ud800 -> b"], "the AI agent")
    result = CliApprover(
        stdin=io.StringIO("n\n"), out=err, is_tty=lambda: True, flush=lambda: None
    ).ask(request)
    err.flush()
    assert not result.approved and b"a\\ud800" in raw.getvalue()


def test_the_agent_banner_does_not_promise_that_every_read_is_asked():
    """A46: pages of an approved site and file names are sent without asking; the text says so."""
    import ghost.__main__ as m

    source = Path(m.__file__).read_text(encoding="utf8")
    assert "only after you approve each read" not in source
    assert "file and folder names, are sent without" in source.replace('"\n        "', "")


def test_run_tool_prints_its_result_before_it_closes_the_browser(monkeypatch, tmp_path, capsys):
    """A48: an interrupt while closing must not lose the output."""
    root = _configure(monkeypatch, tmp_path)
    (root / "a.txt").write_text("hi")

    def interrupted(self):
        raise KeyboardInterrupt

    monkeypatch.setattr("ghost.executor.Executor.end_task", interrupted)
    with pytest.raises(KeyboardInterrupt):
        main(["run-tool", "fs.list_dir", json.dumps({"path": str(root)})])
    assert json.loads(capsys.readouterr().out)["ok"] is True


# --- Phase 5: GHOST_VISION in `info`, `llm-check`, `run-tool` and the agent banner ---------------


def test_info_shows_the_vision_setting_and_model(monkeypatch, capsys):
    assert main(["info", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["config"]["vision"] is False
    assert main(["info"]) == 0
    assert "Vision:    off" in capsys.readouterr().out
    monkeypatch.setenv("GHOST_VISION", "true")
    get_settings.cache_clear()
    assert main(["info", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["config"]["vision"] is True
    assert main(["info"]) == 0
    assert "Vision:    on (GHOST_VISION, model qwen/qwen3.8-27b)" in capsys.readouterr().out


class _VisionModel(_Model):
    vision_model = "fake/vision"

    def __init__(self, answer, *script):
        super().__init__(*script)
        self.answer, self.pictures = answer, []

    def describe(self, png, question, system):
        from ghost.llm import VisionReply

        self.pictures.append((png, question, system))
        return VisionReply(text=self.answer)


def test_llm_check_adds_one_vision_request_with_a_made_up_picture_only_when_vision_is_on(
    monkeypatch, capsys
):
    script = (
        reply(call("fs__move_batch", {"moves": [{"src": "C:/s/a", "dst": "C:/s/b"}]}, id="x")),
        reply(text="ok"),
    )
    off = _VisionModel("7", *script)
    monkeypatch.setattr("ghost.__main__._make_llm", lambda settings: off)
    assert main(["llm-check"]) == 0 and off.pictures == []  # off: no picture, no request
    assert "vision" not in capsys.readouterr().out.lower()

    monkeypatch.setenv("GHOST_VISION", "true")
    get_settings.cache_clear()
    on = _VisionModel("7", *script)
    monkeypatch.setattr("ghost.__main__._make_llm", lambda settings: on)
    assert main(["llm-check"]) == 0
    out = capsys.readouterr().out
    assert "PASS  the vision model read the number in a made-up picture" in out
    ((png, question, system),) = on.pictures
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and "number only" in question and "number" in system

    wrong = _VisionModel("about 7", *script)
    monkeypatch.setattr("ghost.__main__._make_llm", lambda settings: wrong)
    assert main(["llm-check"]) == 1
    assert "FAIL  the vision model did not answer with 7" in capsys.readouterr().out


def test_llm_check_reports_a_failed_vision_request(monkeypatch, capsys):
    from ghost.llm import LLMError

    class Withdrawn(_VisionModel):
        def describe(self, png, question, system):
            raise LLMError(
                "not_found", "the vision model 'x' was not found: set GHOST_VISION_MODEL"
            )

    monkeypatch.setenv("GHOST_VISION", "true")
    get_settings.cache_clear()
    script = (
        reply(call("fs__move_batch", {"moves": [{"src": "C:/s/a", "dst": "C:/s/b"}]}, id="x")),
        reply(text="ok"),
    )
    llm = Withdrawn("", *script)
    monkeypatch.setattr("ghost.__main__._make_llm", lambda settings: llm)
    assert main(["llm-check"]) == 1
    assert "GHOST_VISION_MODEL" in capsys.readouterr().out


def test_run_tool_refuses_a_picture_while_vision_is_off(monkeypatch, tmp_path, capsys):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("GHOST_DESKTOP_APPS", '["notepad"]')
    get_settings.cache_clear()
    code = main(["run-tool", "desktop.describe", '{"window": "w:1", "question": "what?"}'])
    assert code == 3
    assert "pictures are off" in capsys.readouterr().out


def test_the_lazy_vision_function_builds_the_model_only_when_a_picture_is_sent():
    from ghost.__main__ import _lazy_vision
    from ghost.config import Settings
    from ghost.llm import LLMError

    describe = _lazy_vision(Settings(vision=True))  # building it needs no key
    with pytest.raises(LLMError, match="GROQ_API_KEY"):
        describe(b"png", "q", "s")


def test_the_agent_banner_says_whether_vision_is_on(monkeypatch, tmp_path, capsys):
    root = _configure(monkeypatch, tmp_path)
    _use(monkeypatch, reply(finish("failed", "nothing")))
    main(["do", "x"])
    assert "vision: off" in capsys.readouterr().err
    monkeypatch.setenv("GHOST_VISION", "true")
    get_settings.cache_clear()
    monkeypatch.setattr(
        "ghost.__main__._make_llm", lambda settings: _VisionModel("0", reply(finish("failed", "n")))
    )
    main(["do", "x"])
    assert "vision: on (model qwen/qwen3.8-27b, asked every time)" in capsys.readouterr().err
    assert root.exists()
