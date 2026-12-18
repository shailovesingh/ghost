import json

import pytest

from ghost.__main__ import main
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
