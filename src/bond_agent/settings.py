"""Movable project settings with an explicit private environment file."""

import os
from pathlib import Path

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

PROJECT_ROOT = Path(
    os.environ.get("BOND_PROJECT_ROOT", Path(__file__).resolve().parents[2])
).resolve()


class DatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=Path(os.environ.get("BOND_ENV_FILE", PROJECT_ROOT / ".dev/.env")),
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )
    database_url: SecretStr

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: SecretStr) -> SecretStr:
        try:
            parsed = make_url(value.get_secret_value())
            valid = parsed.drivername in {
                "postgresql",
                "postgresql+psycopg",
                "postgres",
            }
            valid = valid and bool(parsed.host and parsed.database and parsed.username)
        except (ArgumentError, ValueError):
            valid = False
        if not valid:
            raise ValueError(
                "DATABASE_URL must be a PostgreSQL URI with host, database and user"
            )
        return value

    @property
    def sqlalchemy_url(self) -> URL:
        return make_url(self.database_url.get_secret_value()).set(
            drivername="postgresql+psycopg"
        )

    @property
    def psycopg_dsn(self) -> str:
        return self.sqlalchemy_url.set(drivername="postgresql").render_as_string(
            hide_password=False
        )


class Settings(DatabaseSettings):
    api_port: int = Field(default=8010, ge=1, le=65535)
    web_port: int = Field(default=3000, ge=1, le=65535)
    public_access_enabled: bool = True
    query_max_concurrency: int = Field(default=8, ge=1)
    data_mode: str = "demo"
    document_publication_mode: str = "automatic"
    document_translation_mode: str = "direct"
    llm_mode: str = "live"
    llm_provider: str = "ollama"
    llm_base_url: str = "http://127.0.0.1:11434/v1"
    llm_model: str = ""
    llm_fallback_model: str = ""
    llm_api_key: SecretStr = SecretStr("ollama")
    llm_require_local: bool = True
    llm_timeout_seconds: int = Field(default=120, gt=0)
    llm_structured_output_method: str = "json_schema"
    llm_context_window: int = Field(default=8192, gt=0)
    llm_input_token_budget: int = Field(default=5120, gt=0)
    llm_max_output_tokens: int = Field(default=2048, gt=0)
    llm_token_safety_margin: int = Field(default=1024, gt=0)
    data_dir: Path = Path(".dev/data")
    embedding_model: str = "intfloat/multilingual-e5-small"
    embedding_revision: str = ""
    embedding_device: str = "cpu"
    embedding_mode: str = "live"
    poc_viewer_token: SecretStr = SecretStr("")
    poc_reviewer_token: SecretStr = SecretStr("")
    poc_admin_token: SecretStr = SecretStr("")
    poc_user_password: SecretStr = SecretStr("")
    poc_admin_password: SecretStr = SecretStr("")
    session_seconds: int = Field(default=28800, gt=0)
    source_freshness_seconds: int = Field(default=93600, gt=0)
    report_terms_expire_after_freshness: bool = False
    source_manual_min_interval_seconds: int = Field(default=0, ge=0, le=86400)
    source_manual_max_runs_per_hour: int = Field(default=60, ge=1, le=1000)
    sec_user_agent: str = ""

    @model_validator(mode="after")
    def validate_general(self):
        self.validate_role_tokens()
        if self.document_publication_mode not in {"automatic", "manual"}:
            raise ValueError("DOCUMENT_PUBLICATION_MODE is invalid")
        if self.document_translation_mode not in {"direct", "strict"}:
            raise ValueError("DOCUMENT_TRANSLATION_MODE is invalid")
        if self.api_port == self.web_port:
            raise ValueError("API_PORT must differ from WEB_PORT")
        if self.data_mode not in {"demo", "live"} or self.llm_mode not in {
            "mock",
            "live",
        }:
            raise ValueError("DATA_MODE or LLM_MODE is invalid")
        if (
            self.llm_input_token_budget
            + self.llm_max_output_tokens
            + self.llm_token_safety_margin
            > self.llm_context_window
        ):
            raise ValueError("LLM token budgets exceed LLM_CONTEXT_WINDOW")
        if self.llm_provider not in {"ollama", "openai", "openai_compatible"}:
            raise ValueError("LLM_PROVIDER is invalid")
        if self.embedding_mode not in {
            "live",
            "mock",
        } or self.llm_structured_output_method not in {"json_schema", "json_mode"}:
            raise ValueError("Embedding mode or structured output method is invalid")
        return self

    def validate_role_tokens(self):
        tokens = [
            getattr(self, "poc_" + role + "_token").get_secret_value()
            for role in ("viewer", "reviewer", "admin")
        ]
        if any(not token.strip() for token in tokens) or len(set(tokens)) != 3:
            raise ValueError("Role tokens must be nonempty and distinct")

    @property
    def resolved_data_dir(self):
        return (PROJECT_ROOT / self.data_dir).resolve()

    def validate_llm(self):
        from urllib.parse import urlsplit

        if self.llm_mode == "mock":
            return
        parsed = urlsplit(self.llm_base_url)
        if not self.llm_model.strip():
            raise ValueError("LLM_MODEL is required")
        if parsed.username or parsed.password or parsed.query:
            raise ValueError("LLM_BASE_URL must not contain credentials or query")
        if self.llm_provider == "ollama":
            local_hosts = {"localhost", "127.0.0.1", "::1"}
            if os.environ.get("BOND_DOCKER_HOST", "").lower() in {"1", "true"}:
                local_hosts.add("host.docker.internal")
            if parsed.scheme not in {"http", "https"} or parsed.hostname not in local_hosts:
                raise ValueError("Ollama must use a local endpoint")
            if self.llm_fallback_model.strip() and "cloud" in self.llm_fallback_model.lower():
                raise ValueError("Ollama fallback must be a local model")
        elif parsed.scheme != "https" or self.llm_api_key.get_secret_value() in {
            "",
            "ollama",
            "YOUR_REAL_API_KEY",
        }:
            raise ValueError("Online models require HTTPS and a real API key")
