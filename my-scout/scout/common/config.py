
"""Settings shared by every service. Values come from environment variables only."""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class CommonSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: str = "local"
    log_level: str = "INFO"
    # Shared secret that proves a call came from inside the system.
    internal_token: str = Field(min_length=24)
    database_url: str = ""
    plugins_dir: str = "plugins"
    plugins_check_seconds: float = 10
    redis_url: str = "redis://localhost:6379/0"
    marketdata_url: str = "http://localhost:8001"
    screener_url: str = "http://localhost:8002"
    agents_url: str = "http://localhost:8003"
    orders_url: str = "http://localhost:8004"