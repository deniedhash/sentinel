from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://sentinel:sentinel@localhost:5432/sentinel"
    log_level: str = "INFO"
    secret_key: SecretStr = SecretStr("")
    admin_api_token: SecretStr = SecretStr("")

    gitlab_base_url: str = "https://gitlab.com"
    gitlab_token: SecretStr = SecretStr("")
    gitlab_webhook_secret: SecretStr = SecretStr("")

    github_api_url: str = "https://api.github.com"
    github_token: SecretStr = SecretStr("")
    github_webhook_secret: SecretStr = SecretStr("")

    ai_provider: Literal["openai", "google"] = "openai"
    ai_model: str = ""  # empty -> provider default (see active_model)
    gemini_api_key: SecretStr = SecretStr("")
    gemini_timeout_seconds: int = Field(120, ge=5)  # per request; agent_max_seconds bounds the whole run
    gemini_max_output_tokens: int = Field(16_384, ge=256)  # per response, incl. any reasoning tokens
    openai_api_key: SecretStr = SecretStr("")
    openai_model: str = "gpt-5.1"

    agent_max_steps: int = Field(15, ge=1)
    agent_max_tool_calls: int = Field(40, ge=1)
    agent_max_tokens: int = Field(200_000, ge=1000)
    agent_max_seconds: int = Field(300, ge=5)

    confidence_threshold: float = Field(0.7, ge=0, le=1)
    max_files_per_review: int = 60
    max_diff_chars: int = 200_000
    max_comments_per_review: int = 15
    max_file_chars: int = 40_000

    worker_poll_seconds: float = 2.0
    job_lease_seconds: int = 900
    job_max_attempts: int = 3
    job_backoff_base_seconds: int = 30

    @property
    def active_model(self) -> str:
        if self.ai_model:
            return self.ai_model
        return "gemma-4-31b-it" if self.ai_provider == "google" else self.openai_model


@lru_cache
def get_settings() -> Settings:
    return Settings()
