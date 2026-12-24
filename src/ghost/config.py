"""Application settings, loaded once from environment variables and `.env`.

Why validate config up front: a typo in a model name or a non-existent allowed
directory should fail at startup with a clear message, not 20 steps into a task.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, HttpUrl, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="GHOST_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    env: Literal["development", "test", "production"] = "development"
    log_level: LogLevel = "INFO"

    # LLM access (Phase 3). Any OpenAI-compatible endpoint; https only, except for localhost.
    llm_base_url: HttpUrl = HttpUrl("https://api.groq.com/openai/v1")
    # Accept the conventional GROQ_API_KEY name as well as GHOST_GROQ_API_KEY.
    groq_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("GROQ_API_KEY", "GHOST_GROQ_API_KEY"),
    )
    # Web search (D65). On by default: nothing is sent without a yes. Without a Tavily key (or
    # with an empty value) there is no search: see `search_ready`.
    web_search: bool = True
    tavily_api_key: SecretStr | None = None
    agent_model: str = "openai/gpt-oss-120b"
    vision_model: str = "qwen/qwen3.8-27b"

    data_dir: Path = Path("data")
    # Directories the agent may touch. Enforced by the policy layer from Phase 1a.
    allowed_roots: list[Path] = Field(default_factory=list)
    # Process names (JSON list, e.g. ["notepad"]) of the desktop apps Ghost may type or click
    # into, and that the agent may read. Empty by default: no desktop input at all (D22). An app
    # on the fixed deny list in `security/desktop.py` can't be listed.
    desktop_apps: list[str] = Field(default_factory=list)
    # Ghost's own browser (Phase 2, D31). Off by default: the browser tools are not offered to the
    # agent and Playwright is not even imported. When on, it opens a visible window.
    browser: bool = False
    # Looking at a window (Phase 5, D42). Off by default: the two picture tools are not offered to
    # the agent, the policy refuses them and no vision request is ever built. When on, each call
    # sends ONE masked picture of ONE window to `vision_model`, after the owner approves it.
    vision: bool = False
    # The port of `ghost ui` (Phase 6, D46). 0 = any free port. Only the port can be chosen: the
    # address is fixed to 127.0.0.1 in code, because a setting is one edit from 0.0.0.0.
    ui_port: int = Field(0, ge=0, le=65535)
    # Memory (Phase 7, D50-D53). On by default: a preference is stored only after the owner's `y` to
    # its exact text, and the task history holds less than the audit log. Off: `memory.db` is not
    # opened, nothing is written, no preferences reach the prompt and the policy refuses every
    # memory tool.
    memory: bool = True
    # The box (Phase 8b, D57, D60): the agent loop runs in a Windows AppContainer with no
    # capabilities, and only the executor, the key and the owner's files stay in this process. On
    # by default, and a box that cannot start means the task does not run (fail closed). False
    # runs the loop in this process, as before. Ignored on Linux (no box there yet).
    sandbox: bool = True

    @field_validator("tavily_api_key", mode="before")
    @classmethod
    def _empty_key_is_none(cls, v: object) -> object:
        if isinstance(v, SecretStr):
            v = v.get_secret_value()
        if isinstance(v, str):
            return v.strip() or None
        return v

    @property
    def search_ready(self) -> bool:
        """Web search is offered only when it is on and there is a key to search with (D65)."""
        return self.web_search and self.tavily_api_key is not None

    def secret_values(self) -> list[str]:
        """Every configured secret, for redaction: the log, the audit log, memory and what is
        sent to the model. A new secret is added here and nowhere else."""
        keys = (self.groq_api_key, self.tavily_api_key)
        values = [k.get_secret_value().strip() for k in keys if k is not None]
        return [v for v in values if v]

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper(cls, v: object) -> object:
        return v.upper() if isinstance(v, str) else v

    @field_validator("llm_base_url")
    @classmethod
    def _safe_llm_url(cls, v: HttpUrl) -> HttpUrl:
        # Prompts and tool results travel to this URL with the API key: no clear text, and no
        # credentials in the URL itself (it is printed by `ghost info` and appears in errors).
        if v.username or v.password:
            raise ValueError("llm_base_url must not contain a user name or password")
        host = (v.host or "").strip("[]").lower()
        if v.scheme != "https" and host not in _LOCAL_HOSTS:
            raise ValueError("llm_base_url must use https (http is allowed only for localhost)")
        return v

    @field_validator("desktop_apps", mode="before")
    @classmethod
    def _check_apps(cls, apps: object) -> object:
        if not isinstance(apps, list):
            return apps  # pydantic reports the type error
        from ghost.security.desktop import listable_app  # lazy: pulls in the desktop models

        checked: list[str] = []
        for name in apps:
            if not isinstance(name, str):
                raise ValueError(f"desktop_apps entries must be strings, got {name!r}")
            key = listable_app(name)
            if key not in checked:
                checked.append(key)
        return checked

    @field_validator("data_dir")
    @classmethod
    def _absolute_data_dir(cls, v: Path) -> Path:
        return v.expanduser().resolve()

    @field_validator("allowed_roots")
    @classmethod
    def _check_roots(cls, roots: list[Path]) -> list[Path]:
        checked = []
        for root in roots:
            root = root.expanduser()
            if not root.is_absolute():
                raise ValueError(f"allowed root must be an absolute path: {root}")
            if not root.is_dir():
                raise ValueError(f"allowed root is not an existing directory: {root}")
            checked.append(root.resolve())
        return checked


@lru_cache
def get_settings() -> Settings:
    return Settings()
