from functools import lru_cache
from pathlib import Path
from typing import Self

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    obsidian_api_key: str
    obsidian_base_url: str = "https://127.0.0.1:27124"
    vault_root: Path
    study_program: str = "Mecatrónica"
    staging_dir: Path | None = None

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @model_validator(mode="after")
    def set_staging_dir(self) -> Self:
        if self.staging_dir is None:
            self.staging_dir = self.vault_root / ".mcp_staging"
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
