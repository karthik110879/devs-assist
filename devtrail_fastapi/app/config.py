from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "sqlite+aiosqlite:///./devtrail.db"
    secret_key: str = "change-me-dev-only-secret-key-32chars"
    fernet_key: str = ""

    github_client_id: str = ""
    github_client_secret: str = ""
    github_redirect_uri: str = "http://localhost:8000/api/me/github/callback"

    shortcut_client_id: str = ""
    shortcut_client_secret: str = ""
    shortcut_redirect_uri: str = "http://localhost:8000/api/me/shortcut/callback"

    anthropic_api_key: str = ""

    intercom_access_token: str = ""

    mail_username: str = ""
    mail_password: str = ""
    mail_from: str = "noreply@devtrail.local"
    mail_server: str = "localhost"
    mail_port: int = 587

    debug: bool = True


settings = Settings()
