from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import bub
from bub import Settings, config
from pydantic import Field, SecretStr, model_validator
from pydantic_settings import SettingsConfigDict

from .scope import DEFAULT_USER_ID


@config(name="http-server")
class HttpServerSettings(Settings):
    model_config = SettingsConfigDict(
        env_prefix="HTTP_SERVER_",
        env_parse_none_str="null",
        extra="ignore",
        env_file=".env",
    )

    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = Field(default=8080, ge=0, le=65535)
    request_timeout_seconds: float = Field(default=300.0, gt=0)
    api_key: SecretStr | None = None
    default_user_id: str = DEFAULT_USER_ID
    workspace_root: str | None = None
    artifact_root: str | None = None
    max_upload_bytes: int = Field(default=32 * 1024 * 1024, gt=0)
    max_files_per_upload: int = Field(default=8, gt=0, le=100)
    max_artifact_bytes: int = Field(default=64 * 1024 * 1024, gt=0)
    max_artifacts_per_response: int = Field(default=20, gt=0, le=100)

    @model_validator(mode="before")
    @classmethod
    def accept_hyphenated_config_keys(cls, values: Any) -> Any:
        if not isinstance(values, Mapping):
            return values
        return {str(key).replace("-", "_"): value for key, value in values.items()}

    @property
    def workspace_path(self) -> Path:
        if self.workspace_root:
            return Path(self.workspace_root).expanduser().resolve()
        return (Path(bub.home) / "http-server-workspace").resolve()

    @property
    def artifact_path(self) -> Path:
        if self.artifact_root:
            return Path(self.artifact_root).expanduser().resolve()
        return (Path(bub.home) / "http-server-artifacts").resolve()

    @property
    def api_key_value(self) -> str | None:
        if self.api_key is None:
            return None
        value = self.api_key.get_secret_value()
        return value if value else None
