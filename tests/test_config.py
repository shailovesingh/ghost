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
