"""Validated runtime configuration; secrets are never included in status output."""

from datetime import time
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    discord_bot_token: SecretStr | None = None
    owner_user_id: int | None = Field(default=None, gt=0)
    discord_guild_id: int | None = Field(default=None, gt=0)
    database_path: Path = Path("data/gujigi.db")
    collection_time: str = "07:00"
    greenhouse_boards: str = ""
    lever_sites: str = ""
    workable_accounts: str = ""
    codex_enabled: bool = False
    codex_spool: Path = Path("/app/spool")
    log_level: str = "INFO"

    @field_validator("collection_time")
    @classmethod
    def valid_collection_time(cls, value: str) -> str:
        parsed = time.fromisoformat(value)
        if len(value) != 5 or parsed.tzinfo is not None:
            raise ValueError("collection time must use HH:MM")
        return value


def board_map(value: str) -> dict[str, str]:
    boards = {}
    for item in value.split(","):
        if not item.strip():
            continue
        if item.count("=") != 1:
            raise ValueError("board configuration must use Company=token")
        company, board = (part.strip() for part in item.split("=", 1))
        if not company or not board:
            raise ValueError("board configuration is incomplete")
        boards[company] = board
    return boards
