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

    # OpenAI: распознавание голоса и понимание задач/команд. Ключ можно не задавать,
    # если его подставляет прокси окружения.
    openai_api_key: str = ""
    stt_model: str = "gpt-4o-transcribe"
    ai_model: str = "gpt-4.1-mini"
    # Выключить ИИ полностью независимо от настроек в боте
    ai_disabled: bool = False

    # Интервалы фоновых циклов, секунды
    scheduler_interval: float = 30.0
    outbox_interval: float = 2.0
    # Максимум попыток доставки уведомления
    notify_max_attempts: int = 5
    # Ограничение размера документа (байт) и запрещённые расширения
    max_file_size: int = 50 * 1024 * 1024
    blocked_extensions: Annotated[list[str], NoDecode] = ["exe", "bat", "cmd", "msi", "scr", "js", "vbs", "ps1", "apk"]

    @field_validator("database_url", mode="after")
    @classmethod
    def _async_driver(cls, v: str) -> str:
        """Railway/Render/Heroku дают postgres:// или postgresql:// — переводим на asyncpg;
        sslmode asyncpg не понимает — заменяем на ssl."""
        for prefix in ("postgres://", "postgresql://"):
            if v.startswith(prefix):
                v = "postgresql+asyncpg://" + v[len(prefix):]
        return v.replace("sslmode=", "ssl=")

    @property
    def sync_database_url(self) -> str:
        return self.database_url.replace("+asyncpg", "").replace("ssl=", "sslmode=")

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
