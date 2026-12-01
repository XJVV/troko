"""Troko Agent configuration — all settings from .env / environment."""

from __future__ import annotations

import json
import os
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ConfigError(ValueError):
    """Invalid or unreadable Troko configuration (message is shown to the user)."""


class MCPServerConfig(BaseModel):
    """One MCP server that Troko launches over stdio."""

    model_config = ConfigDict(extra="forbid")  # a typo like "enable" fails loudly

    # Also used as the tool-name prefix if two servers expose the same tool.
    name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,23}$")
    venv: Path  # interpreter, e.g. ../mcp-vitaos/.venv/bin/python
    module: str = Field(min_length=1)  # run as ``python -m <module>``
    cwd: Path
    src: Path | None = None  # exported as PYTHONPATH when set
    enabled: bool = True
    env: dict[str, str] = Field(default_factory=dict)


class _ServersFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    servers: list[MCPServerConfig]

    @model_validator(mode="after")
    def _names_are_unique(self) -> _ServersFile:
        seen: set[str] = set()
        for server in self.servers:
            if server.name in seen:
                raise ValueError(f"nombre de servidor repetido: {server.name!r}")
            seen.add(server.name)
        return self


def _anchor(path: Path, base: Path) -> Path:
    """Make *path* absolute relative to *base* without resolving symlinks."""
    return Path(os.path.abspath(base / path))


class Settings(BaseSettings):
    """Centralised runtime settings loaded once at startup."""

    # --- Gemini ---------------------------------------------------------
    gemini_api_key: str
    gemini_model: str = "gemini-3.5-flash"
    gemini_thinking_budget: int = 0
    gemini_timeout: int = 30_000
    # Total attempts per request (1 = no retry). Retries on transient 503/504
    # are handled in TrokoAgent with a short exponential backoff.
    gemini_attempts: int = 3

    # --- Audio ----------------------------------------------------------
    sample_rate: int = 16_000
    block_duration: float = 0.1
    silence_threshold: float = 0.018
    silence_seconds: float = 1.1
    max_record_seconds: int = 15

    # --- Whisper --------------------------------------------------------
    whisper_model: str = "base"
    whisper_device: str = "cpu"
    whisper_compute_type: str = "int8"
    # Domain vocabulary that biases Whisper toward proper nouns ("Troko", not "Elatro").
    whisper_initial_prompt: str = (
        "Troko, VitaOS, Obsidian, Inbox, proyectos, estudio, sesión de estudio, "
        "tareas, archivos, carpetas, aplicaciones, Descargas, Documentos, Fedora, Julio."
    )

    # --- Piper TTS ------------------------------------------------------
    piper_model: Path = Path("models/piper/es_ES-davefx-medium.onnx")
    piper_length_scale: float = 0.88

    # --- MCP servers ----------------------------------------------------
    # servers.json lists every MCP server to launch (relative paths inside it
    # are resolved against the file's own directory). If the file does not
    # exist, Troko falls back to one "vitaos" server built from the fields below.
    mcp_servers_file: Path = Path("servers.json")

    # --- MCP VitaOS server (fallback when servers.json is absent) --------
    mcp_server_venv: Path = Path("../mcp-vitaos/.venv/bin/python")
    mcp_server_module: str = "mcp_vitaos.server"
    mcp_server_cwd: Path = Path("../mcp-vitaos")
    mcp_server_src: Path = Path("../mcp-vitaos/src")

    # --- System prompt --------------------------------------------------
    system_prompt: str = (
        "Eres Troko, asistente personal de voz de Julio en Fedora Linux. "
        "Responde de forma natural, directa y muy breve en español "
        "(1 a 3 oraciones). NUNCA uses asteriscos, listas ni formato Markdown. "
        "Cuando el sistema ejecute save_study_record y te devuelva un borrador, "
        "lee en voz alta un resumen del borrador y pregunta al usuario si lo "
        "confirma o lo descarta. No confirmes ni descartes por tu cuenta."
    )

    # --- Exit keywords --------------------------------------------------
    exit_keywords: list[str] = [
        "adiós",
        "adios",
        "detente",
        "apágate",
        "salir",
    ]

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
    )

    def load_mcp_servers(self) -> list[MCPServerConfig]:
        """Return the MCP servers to launch, validated.

        Raises ``ConfigError`` with a readable message if ``servers.json``
        exists but is malformed.
        """
        path = self.mcp_servers_file
        if not path.is_file():
            return [
                MCPServerConfig(
                    name="vitaos",
                    venv=self.mcp_server_venv,
                    module=self.mcp_server_module,
                    cwd=self.mcp_server_cwd,
                    src=self.mcp_server_src,
                )
            ]

        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError(f"No se pudo leer {path}: {exc}") from exc

        try:
            parsed = _ServersFile.model_validate(raw)
        except ValidationError as exc:
            details = "; ".join(
                f"{'.'.join(str(part) for part in err['loc']) or 'archivo'}: {err['msg']}"
                for err in exc.errors()
            )
            raise ConfigError(f"{path} no es válido: {details}") from exc

        base = Path(os.path.abspath(path)).parent
        return [
            server.model_copy(
                update={
                    "venv": _anchor(server.venv, base),
                    "cwd": _anchor(server.cwd, base),
                    "src": _anchor(server.src, base) if server.src else None,
                }
            )
            for server in parsed.servers
        ]
