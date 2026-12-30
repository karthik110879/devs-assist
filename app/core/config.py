from functools import lru_cache

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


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


@lru_cache
def get_settings() -> Settings:
    return Settings()
