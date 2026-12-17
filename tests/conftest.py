import os

import pytest

from ghost.config import get_settings


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    """Each test sees no GHOST_*/GROQ_* variables and no .env file."""
    for key in list(os.environ):
        if key.startswith(("GHOST_", "GROQ_")):
            monkeypatch.delenv(key)
    monkeypatch.chdir(tmp_path)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
