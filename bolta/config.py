from __future__ import annotations

from functools import lru_cache
from typing import Annotated

from pydantic import field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Config(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    bot_token: str = ""
    owner_ids: Annotated[list[int], NoDecode] = []
    database_url: str = "sqlite+aiosqlite:///./bolta.db"
    default_timezone: str = "Asia/Tashkent"
    log_level: str = "INFO"

    # Интервалы фоновых циклов, секунды
    scheduler_interval: float = 30.0
    outbox_interval: float = 2.0
    # Максимум попыток доставки уведомления
    notify_max_attempts: int = 5
    # Ограничение размера документа (байт) и запрещённые расширения
    max_file_size: int = 50 * 1024 * 1024
    blocked_extensions: Annotated[list[str], NoDecode] = ["exe", "bat", "cmd", "msi", "scr", "js", "vbs", "ps1", "apk"]

    @field_validator("owner_ids", mode="before")
    @classmethod
    def _split_ids(cls, v):
        if isinstance(v, int):
            return [v]
        if isinstance(v, str):
            return [int(x) for x in v.replace(";", ",").split(",") if x.strip()]
        return v

    @field_validator("blocked_extensions", mode="before")
    @classmethod
    def _split_ext(cls, v):
        if isinstance(v, str):
            return [x.strip().lower().lstrip(".") for x in v.split(",") if x.strip()]
        return v


@lru_cache
def get_config() -> Config:
    return Config()
