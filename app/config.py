"""Application configuration loaded from environment variables and optional .env."""

import uuid
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings compatible with local .env and Coolify/bws env injection."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    llm_api_key: str = Field(default="")
    llm_base_url: str = Field(default="https://opencode.ai/zen/go/v1")
    llm_model: str = Field(default="deepseek-v4.1-flash")

    default_profile: str = Field(default="support")
    data_dir: Path = Field(default=Path("./data"))
    skills_dir: Path = Field(default=Path("./skills"))

    api_host: str = Field(default="0.0.0.0")
    api_port: int = Field(default=8000)
    web_access_code: str = Field(default="")
    admin_access_code: str = Field(default="")
    enable_web_upload: bool = Field(default=True)
    max_upload_mb: int = Field(default=25, ge=1, le=200)

    telegram_bot_token: str = Field(default="")
    telegram_allowlist: str = Field(default="")
    api_base_url: str = Field(default="http://api:8000")

    def profile_db_path(self, profile: str | None = None) -> Path:
        """Return path to SQLite database for the given or default profile."""
        active_profile = profile or self.default_profile
        return self.data_dir / f"{active_profile}.db"

    @property
    def checkpoints_db_path(self) -> Path:
        """Return path to SQLite database holding LangGraph checkpoints and tg_sessions."""
        return self.data_dir / "checkpoints.db"

    def skill_path(self, profile: str | None = None) -> Path:
        """Return path to SKILL.md for the given or default profile."""
        active_profile = profile or self.default_profile
        return self.skills_dir / f"{active_profile}-qa" / "SKILL.md"


def build_llm_extra_headers(
    base_url: str,
    session_id: str | None = None,
) -> dict[str, str]:
    """Return provider-specific routing headers (e.g. x-opencode-session for OpenCode Go)."""
    host = (urlparse(base_url).hostname or "").lower()
    if host == "opencode.ai" or host.endswith(".opencode.ai"):
        resolved = (session_id or "").strip() or f"fts5-{uuid.uuid4().hex}"
        return {"x-opencode-session": resolved}
    return {}


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()
