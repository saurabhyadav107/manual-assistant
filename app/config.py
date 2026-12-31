"""All settings come from environment variables or the .env file."""
from functools import lru_cache
from pathlib import Path

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore", env_ignore_empty=True)

    app_env: str = "development"  # "production" turns on the strict checks below
    secret_key: str = ""
    session_hours: int = 12
    storage_dir: Path = ROOT / "storage"
    log_dir: Path = ROOT / "logs"

    db_server: str = r"localhost\SQLEXPRESS"
    db_name: str = "ManualAssistant"
    db_user: str = ""  # blank = Windows sign-in
    db_password: str = ""
    db_driver: str = ""  # blank = newest installed ODBC driver
    db_encrypt: bool = True
    db_trust_certificate: bool = False

    gemini_api_key: str = ""
    gemini_model: str = "gemini-4-hydrogen"
    gemini_thinking: str = "medium"
    gemini_embed_model: str = "gemini-embedding-2"
    gemini_embed_dims: int = 768
    gemini_base_url: str = ""
    gemini_timeout_seconds: int = 60
    local_embed_model: str = "sentence-transformers/all-MiniLM-L6-v2"

    azure_search_endpoint: str = ""  # both blank = vectors are searched from SQL
    azure_search_key: str = ""
    azure_search_index: str = "manuals"

    agent_max_steps: int = 8
    agent_deadline_seconds: int = 150
    chat_per_minute: int = 10
    chat_per_day: int = 300
    max_upload_mb: int = 100
    max_pages: int = 400
    extract_timeout_seconds: int = 1800
    index_refresh_seconds: int = 15

    @property
    def production(self) -> bool:
        return self.app_env.lower() == "production"

    @property
    def use_azure(self) -> bool:
        return bool(self.azure_search_endpoint and self.azure_search_key)

    @model_validator(mode="after")
    def _check(self):
        if len(self.secret_key) < 32:
            raise ValueError("SECRET_KEY must be at least 32 characters. Create one with: "
                             'python -c "import secrets; print(secrets.token_urlsafe(48))"')
        if bool(self.azure_search_endpoint) != bool(self.azure_search_key):
            raise ValueError("Set both AZURE_SEARCH_ENDPOINT and AZURE_SEARCH_KEY, or neither")
        if self.db_user and not self.db_password:
            raise ValueError("DB_PASSWORD is required when DB_USER is set")
        return self


@lru_cache
def settings() -> Settings:
    return Settings()
