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

    # LLM access (used from Phase 3). Any OpenAI-compatible endpoint.
    llm_base_url: HttpUrl = HttpUrl("https://api.groq.com/openai/v1")
    # Accept the conventional GROQ_API_KEY name as well as GHOST_GROQ_API_KEY.
    groq_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("GROQ_API_KEY", "GHOST_GROQ_API_KEY"),
    )
    agent_model: str = "openai/gpt-oss-120b"
    vision_model: str = "qwen/qwen3.8-27b"

    data_dir: Path = Path("data")
    # Directories the agent may touch. Enforced by the policy layer from Phase 1a.
    allowed_roots: list[Path] = Field(default_factory=list)

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper(cls, v: object) -> object:
        return v.upper() if isinstance(v, str) else v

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
