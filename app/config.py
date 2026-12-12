from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables or .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Hospital Bulk Processing System"
    app_version: str = "0.1.0"

    upstream_base_url: str = "https://hospital-directory.onrender.com"
    connect_timeout_seconds: float = 30.0
    request_timeout_seconds: float = 60.0

    max_retries: int = 3
    retry_base_delay_seconds: float = 0.5
    retry_max_delay_seconds: float = 10.0

    concurrency_limit: int = 5
    max_csv_rows: int = 20
    max_upload_bytes: int = 1_048_576


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings."""
    return Settings()
