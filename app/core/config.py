from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

LlmProvider = Literal["gemini", "openai", "anthropic"]
ReasoningEffort = Literal["low", "medium", "high", "xhigh"]


class Settings(BaseSettings):
    """The only place that reads environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,
    )

    app_name: str = "devs-assist"
    log_level: str = "INFO"
    cors_origins: str = ""
    health_check_timeout_seconds: float = 2.0

    neo4j_uri: str | None = None
    neo4j_username: str | None = None
    neo4j_password: SecretStr | None = None
    neo4j_database: str = "neo4j"
    neo4j_tls_ca_file: str | None = None

    postgres_host: str | None = None
    postgres_port: int = 5432
    postgres_db: str | None = None
    postgres_user: str | None = None
    postgres_password: SecretStr | None = None

    embedding_model: str = "sentence-transformers/all-MiniLM-L6-v2"
    embedding_dimensions: int = 384

    git_clone_timeout_seconds: float = 60.0
    git_clone_max_bytes: int = 104_857_600
    ingest_workspace_dir: str = "data/workspaces"
    ingest_keep_workspace: bool = False
    ingest_file_max_bytes: int = 1_048_576
    ingest_chunk_max_chars: int = Field(default=800, ge=400)
    ingest_supplementary_file_max_bytes: int = Field(default=262_144, ge=0)
    ingest_supplementary_total_max_bytes: int = Field(default=10_485_760, ge=0)

    llm_provider: LlmProvider = "gemini"
    llm_model: str | None = None
    gemini_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None
    llm_reasoning_effort: ReasoningEffort | None = None
    llm_max_output_tokens: int | None = Field(default=None, gt=0)
    # 0 turns a limit off. The defaults match the Gemini free tier.
    llm_requests_per_minute: int = Field(default=5, ge=0)
    llm_requests_per_day: int = Field(default=20, ge=0)

    # The defaults fit the Gemini free tier.
    query_answer_max_requests: int = Field(default=5, ge=1)
    query_answer_max_tool_calls: int = Field(default=20, ge=1)
    query_answer_max_seconds: float = Field(default=180.0, gt=0)
    query_answer_review_rounds: int = Field(default=0, ge=0)
    query_plan_max_requests: int = Field(default=8, ge=1)
    query_plan_max_tool_calls: int = Field(default=30, ge=1)
    query_plan_max_seconds: float = Field(default=300.0, gt=0)
    query_plan_review_rounds: int = Field(default=1, ge=0)
    query_max_tokens: int = Field(default=400_000, ge=10_000)
    query_max_context_tokens: int = Field(default=100_000, ge=10_000)
    query_max_concurrent: int = Field(default=1, ge=1)

    @field_validator(
        "neo4j_uri",
        "neo4j_username",
        "neo4j_tls_ca_file",
        "postgres_host",
        "postgres_db",
        "postgres_user",
        mode="before",
    )
    @classmethod
    def _blank_optional_str(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @field_validator("neo4j_password", "postgres_password", mode="before")
    @classmethod
    def _blank_password_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("postgres_port", mode="before")
    @classmethod
    def _blank_port_to_default(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return 5432
        return value

    @field_validator("neo4j_database", mode="before")
    @classmethod
    def _blank_database_to_default(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return "neo4j"
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("embedding_model", mode="before")
    @classmethod
    def _blank_embedding_model_to_default(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return "sentence-transformers/all-MiniLM-L6-v2"
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("embedding_dimensions", mode="before")
    @classmethod
    def _blank_embedding_dimensions_to_default(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return 384
        return value

    @field_validator("git_clone_timeout_seconds", mode="before")
    @classmethod
    def _blank_clone_timeout_to_default(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return 60.0
        return value

    @field_validator("git_clone_max_bytes", mode="before")
    @classmethod
    def _blank_clone_max_bytes_to_default(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return 104_857_600
        return value

    @field_validator("ingest_workspace_dir", mode="before")
    @classmethod
    def _blank_workspace_dir_to_default(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return "data/workspaces"
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("ingest_keep_workspace", mode="before")
    @classmethod
    def _blank_keep_workspace_to_default(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return False
        return value

    @field_validator("ingest_chunk_max_chars", mode="before")
    @classmethod
    def _blank_chunk_max_chars_to_default(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return 800
        return value

    @field_validator("ingest_file_max_bytes", mode="before")
    @classmethod
    def _blank_file_max_bytes_to_default(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return 1_048_576
        return value

    @field_validator("ingest_supplementary_file_max_bytes", mode="before")
    @classmethod
    def _blank_supplementary_file_max_bytes_to_default(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return 262_144
        return value

    @field_validator("ingest_supplementary_total_max_bytes", mode="before")
    @classmethod
    def _blank_supplementary_total_max_bytes_to_default(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return 10_485_760
        return value

    @field_validator("llm_provider", mode="before")
    @classmethod
    def _blank_llm_provider_to_default(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return "gemini"
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("llm_reasoning_effort", mode="before")
    @classmethod
    def _blank_llm_effort_to_none(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower() or None
        return value

    @field_validator(
        "llm_model",
        "gemini_api_key",
        "openai_api_key",
        "anthropic_api_key",
        "llm_max_output_tokens",
        mode="before",
    )
    @classmethod
    def _blank_llm_value_to_none(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip() or None
        return value

    @field_validator("llm_requests_per_minute", mode="before")
    @classmethod
    def _blank_llm_per_minute_to_default(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return 5
        return value

    @field_validator("llm_requests_per_day", mode="before")
    @classmethod
    def _blank_llm_per_day_to_default(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return 20
        return value

    @field_validator(
        "query_answer_max_requests",
        "query_answer_max_tool_calls",
        "query_answer_max_seconds",
        "query_answer_review_rounds",
        "query_plan_max_requests",
        "query_plan_max_tool_calls",
        "query_plan_max_seconds",
        "query_plan_review_rounds",
        "query_max_tokens",
        "query_max_context_tokens",
        "query_max_concurrent",
        mode="before",
    )
    @classmethod
    def _blank_query_limit_to_default(cls, value: object, info: ValidationInfo) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return cls.model_fields[str(info.field_name)].default
        return value

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def neo4j_configured(self) -> bool:
        return bool(self.neo4j_uri and self.neo4j_username and self.neo4j_password)

    @property
    def postgres_configured(self) -> bool:
        return bool(
            self.postgres_host
            and self.postgres_db
            and self.postgres_user
            and self.postgres_password
        )

    @property
    def llm_model_name(self) -> str | None:
        """The chosen model. Only Gemini has a default, so a key never picks a paid model."""
        if self.llm_model is None and self.llm_provider == "gemini":
            return "gemini-4-hydrogen"
        return self.llm_model

    @property
    def llm_api_key(self) -> SecretStr | None:
        return {
            "gemini": self.gemini_api_key,
            "openai": self.openai_api_key,
            "anthropic": self.anthropic_api_key,
        }[self.llm_provider]

    @property
    def llm_configured(self) -> bool:
        return bool(self.llm_model_name and self.llm_api_key)


@lru_cache
def get_settings() -> Settings:
    return Settings()
