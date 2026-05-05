from __future__ import annotations

from bub import Settings, config
from pydantic import Field
from pydantic_settings import SettingsConfigDict

from .adapters import ServiceConfig


@config(name="server")
class ServerSettings(Settings):
    model_config = SettingsConfigDict(
        env_prefix="BUB_SERVER_",
        env_parse_none_str="null",
        extra="ignore",
        env_file=".env",
    )

    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 8080
    request_timeout_seconds: float = 300.0
    workspace_root: str | None = None
    database_path: str | None = None
    services: list[ServiceConfig] = Field(default_factory=list)
