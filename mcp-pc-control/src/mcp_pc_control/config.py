"""Settings and the pc-control.json permission policy."""

from __future__ import annotations

import json
import logging
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger("mcp_pc_control")

PROJECT_ROOT = Path(__file__).resolve().parents[2]  # .../mcp-pc-control


class ConfigError(ValueError):
    """Invalid or unreadable pc-control.json (the message says what to fix)."""


# Hard minimum: always blocked, whatever pc-control.json lists (it can only add more).
BUILTIN_BLOCKED_PATHS: tuple[str, ...] = (
    "~/.ssh",
    "~/.gnupg",
    "~/.aws",
    "~/.kube",
    "~/.docker",
    "~/.netrc",
    "~/.password-store",
    "~/.mozilla",
    "~/.local/share/keyrings",
    "**/.env",
    "**/.git",
    "**/.venv",
)


def _location(value: str, *, allow_glob: bool = False) -> str:
    value = value.strip()
    if value.startswith(("~", "/")) or (allow_glob and value.startswith("**/")):
        return value
    kind = "empezar con ~, / o **/" if allow_glob else "empezar con ~ o /"
    raise ValueError(f"{value!r} debe {kind}")


class PathsPolicy(BaseModel):
    """Where the tools may look (allowed_roots), never touch (blocked_paths) or reorganize."""

    model_config = ConfigDict(extra="forbid")

    allowed_roots: list[str] = Field(default_factory=lambda: ["~"])
    blocked_paths: list[str] = Field(default_factory=list)
    organize_roots: list[str] = Field(default_factory=list)

    @field_validator("allowed_roots", "organize_roots")
    @classmethod
    def _roots(cls, values: list[str]) -> list[str]:
        return [_location(v) for v in values]

    @field_validator("blocked_paths")
    @classmethod
    def _blocked(cls, values: list[str]) -> list[str]:
        return [_location(v, allow_glob=True) for v in values]


class AppSpec(BaseModel):
    """An application the user can ask for by name ("abre Obsidian")."""

    model_config = ConfigDict(extra="forbid")

    command: list[str] = Field(min_length=1)  # argv, run without a shell
    confirm: bool = False  # True: ask the user before launching it
    # Process name checked with ``pgrep -x`` to avoid opening it twice.
    # None -> basename of command[0]; "" -> never check (e.g. terminals, file managers).
    process: str | None = None


class CommandSpec(BaseModel):
    """A vetted command. Reserved: no tool runs these yet (second cut)."""

    model_config = ConfigDict(extra="forbid")

    command: list[str] = Field(min_length=1)
    confirm: bool = True


class CommandsPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allowed: dict[str, CommandSpec] = Field(default_factory=dict)


class PolicyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paths: PathsPolicy = Field(default_factory=PathsPolicy)
    apps: dict[str, AppSpec] = Field(default_factory=dict)
    commands: CommandsPolicy = Field(default_factory=CommandsPolicy)


def safe_default_policy() -> PolicyConfig:
    """Used when pc-control.json is missing: browse-only, nothing can change or launch."""
    return PolicyConfig(
        paths=PathsPolicy(allowed_roots=["~"], blocked_paths=[], organize_roots=[]),
        apps={},
        commands=CommandsPolicy(),
    )


def load_policy(path: Path) -> PolicyConfig:
    """Read and validate *path*; fall back to the safe browse-only policy if it is absent."""
    if not path.is_file():
        logger.warning(
            "%s not found: using the safe default policy (browse-only, no organizing, no apps).",
            path,
        )
        return safe_default_policy()

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"No se pudo leer {path}: {exc}") from exc

    try:
        return PolicyConfig.model_validate(raw)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(part) for part in err['loc']) or 'archivo'}: {err['msg']}"
            for err in exc.errors()
        )
        raise ConfigError(f"{path} no es válido: {details}") from exc


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    pc_control_config: Path = PROJECT_ROOT / "pc-control.json"
    pc_staging_dir: Path = PROJECT_ROOT / ".pc_staging"
    pc_history_dir: Path = PROJECT_ROOT / ".pc_history"
    pc_home: Path = Field(default_factory=Path.home)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
