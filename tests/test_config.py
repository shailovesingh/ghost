import json

import pytest
from pydantic import ValidationError

from ghost.config import Settings

FAKE_KEY = "gsk_testsecret1234567890"


def test_defaults():
    s = Settings()
    assert s.env == "development"
    assert s.log_level == "INFO"
    assert s.agent_model == "openai/gpt-oss-120b"
    assert s.groq_api_key is None
    assert s.allowed_roots == []
    assert s.data_dir.is_absolute()


def test_invalid_log_level_fails(monkeypatch):
    monkeypatch.setenv("GHOST_LOG_LEVEL", "nonsense")
    with pytest.raises(ValidationError, match="log_level"):
        Settings()


def test_log_level_is_case_insensitive(monkeypatch):
    monkeypatch.setenv("GHOST_LOG_LEVEL", "debug")
    assert Settings().log_level == "DEBUG"


def test_api_key_is_never_exposed(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", FAKE_KEY)
    s = Settings()
    assert s.groq_api_key.get_secret_value() == FAKE_KEY
    for text in (repr(s), str(s), s.model_dump_json()):
        assert FAKE_KEY not in text


def test_allowed_roots_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GHOST_ALLOWED_ROOTS", json.dumps([str(tmp_path)]))
    assert Settings().allowed_roots == [tmp_path.resolve()]


@pytest.mark.parametrize("root", ["relative/dir", "{tmp}/does-not-exist"])
def test_bad_allowed_roots_fail(monkeypatch, tmp_path, root):
    monkeypatch.setenv("GHOST_ALLOWED_ROOTS", json.dumps([root.format(tmp=tmp_path)]))
    with pytest.raises(ValidationError, match="allowed_roots"):
        Settings()


# --- Phase 3: the desktop allow-list ----------------------------------------------------------


def test_desktop_apps_default_to_none():
    assert Settings().desktop_apps == []


def test_desktop_apps_come_from_a_json_env_var_and_are_normalised(monkeypatch):
    monkeypatch.setenv("GHOST_DESKTOP_APPS", '["Notepad.EXE", "calc", "notepad"]')
    assert Settings().desktop_apps == ["notepad", "calc"]


@pytest.mark.parametrize(
    "name",
    [
        "cmd", "powershell", "WindowsTerminal", "explorer", "chrome", "msedge", "firefox", "Code",
        "KeePassXC", "taskmgr", "mstsc", "osk", "regedit", "conhost", "StartMenuExperienceHost",
    ],
)  # fmt: skip
def test_an_app_on_the_deny_list_cannot_be_listed(name):
    with pytest.raises(ValidationError, match="deny list"):
        Settings(desktop_apps=[name])


@pytest.mark.parametrize("name", ["applicationframehost", "ApplicationFrameHost.exe", "svchost"])
def test_generic_hosts_cannot_be_listed(name):
    with pytest.raises(ValidationError, match="many programs"):
        Settings(desktop_apps=[name])


@pytest.mark.parametrize(
    "name", ["", "  ", ".exe", "C:\\x\\notepad.exe", "a/b", "a:b", "x*", "a\nb"]
)
def test_names_that_are_not_process_names_are_refused(name):
    with pytest.raises(ValidationError, match="not a process name"):
        Settings(desktop_apps=[name])


def test_desktop_apps_must_be_strings(monkeypatch):
    with pytest.raises(ValidationError, match="strings"):
        Settings(desktop_apps=[3])
    monkeypatch.setenv("GHOST_DESKTOP_APPS", "notepad")  # not JSON
    with pytest.raises(Exception, match="desktop_apps"):
        Settings()
