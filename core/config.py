"""Application settings, loaded once from the environment / ``.env``.

Every tunable lives here so the rest of the code never reads ``os.environ``.
The connection defaults match the services in ``docker-compose.yml``, so a
copied ``.env.example`` works with ``docker compose up -d`` out of the box.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

STORAGE_CHANNEL_EXAMPLE_ID = -1001234567890


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=False
    )

    environment: Literal["production", "test"] = "production"
    log_level: str = "INFO"

    # ---- Telegram ----
    api_id: int = 0
    api_hash: str = ""
    bot_token: str = ""
    session_name: str = "cutly"
    session_string: str = ""
    # The owner: always an admin, never stored in (or removable from) the database.
    admin_master: int | None = None
    # Optional copy of each upload, used to refresh expired Telegram references.
    storage_channel_id: int = 0

    # ---- PostgreSQL ----
    db_url: str = "postgresql+asyncpg://cutly:cutly@127.0.0.1:25432/cutly"
    db_pool_size: int = Field(10, gt=0)
    db_max_overflow: int = Field(20, ge=0)
    db_pool_timeout: float = Field(30, gt=0)
    db_pool_recycle: int = Field(1800, ge=-1)
    # asyncpg has no statement timeout by default; a stuck query would hold its
    # connection until restart.
    db_command_timeout: int = Field(60, gt=0)
    db_echo: bool = False

    # ---- Redis ----
    # The cache Redis is disposable (LRU eviction is fine); the state Redis holds
    # conversations, upload sessions and the Celery queue, so it must not evict.
    redis_cache_url: str = "redis://127.0.0.1:26379/0"
    redis_state_url: str = "redis://127.0.0.1:26380/0"
    redis_max_connections: int = Field(64, gt=0)
    # Empty means: use the state Redis.
    celery_broker_url: str = ""

    # ---- Cache & state lifetimes (seconds) ----
    # Entities are written through on every change; the TTL only bounds the
    # damage of a rare read/write race and keeps cold keys from living forever.
    cache_ttl_seconds: int = Field(300, gt=0)
    # Only a *positive* membership answer is cached (see bot.membership).
    forced_join_cache_seconds: int = Field(60, gt=0)
    # An abandoned conversation or upload session expires on its own.
    conversation_ttl_seconds: int = Field(86_400, gt=0)
    # last_active_at is written at most once per window per user, instead of on
    # every message; broadcast segments only need day-level precision.
    activity_touch_seconds: int = Field(300, gt=0)

    # ---- Abuse protection ----
    # Updates one user may send per window; extra ones are dropped (one notice).
    user_rate_limit: int = Field(30, gt=0)
    user_rate_window_seconds: int = Field(10, gt=0)
    # Wrong passwords allowed per user and link per window (brute-force guard;
    # it also caps how much scrypt CPU one user can make the bot spend).
    password_attempts: int = Field(5, gt=0)
    password_window_seconds: int = Field(900, gt=0)

    # ---- Background workers ----
    # True: ``python main.py`` also starts the Celery worker and beat processes.
    # Set False when they run as separate services (e.g. several worker hosts).
    embedded_workers: bool = True
    worker_concurrency: int = Field(4, gt=0)

    # ---- Features ----
    delete_after_seconds: int = Field(30, gt=0)
    upload_max_files: int = Field(100, gt=0, le=32768)
    broadcast_rate_per_second: float = Field(15, gt=0, allow_inf_nan=False)
    broadcast_page_size: int = Field(200, gt=0, le=1000)
    timezone: str = "Asia/Tehran"
    creator_username: str = ""

    # ---- Backups ----
    backup_dir: Path = Path("backup")
    restore_max_bytes: int = Field(2 * 1024**3, gt=0)
    pg_dump_path: str = ""
    pg_restore_path: str = ""
    pg_tool_timeout: int = Field(900, gt=0)

    @field_validator("storage_channel_id", mode="before")
    @classmethod
    def empty_storage_channel_id(cls, value: object) -> object:
        return 0 if isinstance(value, str) and not value.strip() else value

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as error:
            raise ValueError("unknown timezone") from error
        return value

    @property
    def broker_url(self) -> str:
        return self.celery_broker_url or self.redis_state_url


@lru_cache
def get_settings() -> Settings:
    return Settings()
