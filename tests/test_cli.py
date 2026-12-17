import json

from ghost.__main__ import main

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
