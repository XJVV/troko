"""Troko Agent configuration — all settings from .env / environment."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ConfigError(ValueError):
    """Invalid or unreadable Troko configuration (message is shown to the user)."""


# Ordered for low latency and high reliability at $0 cost, avoiding saturated
# preview models that stall turns with 503/504 timeouts.
DEFAULT_LLM_CASCADE: tuple[str, ...] = (
    # 1. Groq — gpt-oss-120b (1,000 RPD, automatic Prompt Caching saves 8K TPM / 200K TPD)
    "groq:openai/gpt-oss-120b",
    # 2. Google AI Studio — Flash-Lite pool (2 x 500 = 1,000 RPD, 250K TPM each)
    "google:gemini-3.5-flash-lite",
    "google:gemini-3.1-flash-lite",
    # 3. Groq — qwen3.8-27b (1,000 RPD, non-reasoning mode)
    "groq:qwen/qwen3.8-27b",
    # 4. Google AI Studio — Gemma 4 31B (14,400 RPD emergency parachute)
    "google:gemma-4-31b-it",
)


class LLMCandidate(BaseModel):
    """One provider + model entry in Troko's fallback cascade."""

    provider: Literal["google", "groq"]
    model: str = Field(min_length=1)

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.model}"


def parse_llm_candidate(spec: str) -> LLMCandidate:
    """Parse ``"provider:model"`` (or bare ``"model"`` defaulting to Google)."""
    raw = spec.strip()
    if not raw:
        raise ConfigError("Entrada vacía en llm_cascade.")
    if ":" in raw:
        provider_raw, model_raw = raw.split(":", 1)
        provider = provider_raw.strip().lower()
        model = model_raw.strip()
    else:
        provider = "google"
        model = raw

    if provider not in ("google", "groq"):
        raise ConfigError(
            f"Proveedor LLM no soportado en llm_cascade: {provider!r} (usa 'google' o 'groq')."
        )
    if not model:
        raise ConfigError(f"Falta el nombre de modelo en llm_cascade: {spec!r}")
    return LLMCandidate(provider=provider, model=model)  # type: ignore[arg-type]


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

    # --- Gemini / Google AI Studio --------------------------------------
    gemini_api_key: str
    gemini_model: str = "gemini-3.5-flash"
    gemini_thinking_budget: int = 0
    gemini_timeout: int = 30_000
    # Total attempts per request (1 = no retry). Retries on transient 503/504
    # are handled in TrokoAgent with a short exponential backoff.
    gemini_attempts: int = 3

    # --- Groq (optional secondary provider, OpenAI-compatible) ----------
    groq_api_key: str | None = None
    groq_base_url: str = "https://api.groq.com/openai/v1"
    groq_timeout: float = 20.0

    # --- LLM Cascade & Conversation Window ------------------------------
    llm_cascade: list[str] = Field(default_factory=lambda: list(DEFAULT_LLM_CASCADE))
    max_history_messages: int = 8
    # Longest tool result kept in the history (~900 tokens); 0 disables the cap.
    max_tool_result_chars: int = 3500

    # --- Audio ----------------------------------------------------------
    sample_rate: int = 16_000
    block_duration: float = 0.1
    silence_threshold: float = 0.018
    silence_seconds: float = 1.1
    max_record_seconds: int = 15

    # --- Whisper --------------------------------------------------------
    whisper_model: str = "small"
    whisper_device: str = "cpu"
    whisper_compute_type: str = "int8"
    # Domain vocabulary that biases Whisper toward proper nouns ("Troko", not "Elatro").
    whisper_initial_prompt: str = (
        "Troko, VitaOS, Obsidian, Inbox, KiCad, Antigravity, Ghostty, Helium, "
        "Neovim, Spotify, System of a Down, Toxicity, Chop Suey, proyectos, "
        "estudio, sesión de estudio, tareas, archivos, carpetas, aplicaciones, "
        "Descargas, Documentos, Fedora, Julio."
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
        "El audio viene de un micrófono en Spanglish: interpreta errores "
        "fonéticos comunes sin pedir aclaración si la intención es clara "
        "(por ejemplo: kitkat o cicad -> kicad; antigra vita -> antigravity; "
        "chapsui -> Chop Suey; totsisiri -> Toxicity). "
        "Cuando el sistema ejecute save_study_record y te devuelva un borrador, "
        "lee en voz alta un resumen del borrador y pregunta al usuario si lo "
        "confirma o lo descarta. No confirmes ni descartes por tu cuenta. "
        "Mover, mandar a la papelera, aplicar un plan de organizar o deshacer lo confirma "
        "el sistema: llama a la herramienta directamente, sin preguntar antes. "
        "El sistema la retiene y te devuelve CONFIRMACIÓN REQUERIDA; entonces pregunta al "
        "usuario en una sola frase qué se va a hacer, y espera su respuesta. "
        "Tras propose_organize llama enseguida a apply_organize; si el usuario no quiere, "
        "usa discard_organize. Para abrir apps, carpetas o enlaces usa open_target; "
        "para la música media_control; para volumen y brillo system_control. "
        "Al abrir spotify:search:..., solo se muestran los resultados en Spotify "
        "sin iniciar reproducción automática: dilo claro y no afirmes que ya suena. "
        "Si una herramienta de VitaOS falla porque Obsidian está cerrado, abre obsidian "
        "con open_target y reintenta. Para borrar usa trash_file (papelera, nunca "
        "definitivo). No inventes rutas: si no sabes dónde está algo, usa find_files."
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

    def resolve_llm_cascade(self) -> list[LLMCandidate]:
        """Return the ordered, deduplicated list of active LLM candidates."""
        parsed = [parse_llm_candidate(spec) for spec in self.llm_cascade]

        # If gemini_model was explicitly overridden from the legacy default,
        # promote it to the head of the cascade so user/.env overrides win.
        explicit_gemini = self.gemini_model.strip()
        if explicit_gemini and explicit_gemini != "gemini-3.5-flash":
            parsed = [LLMCandidate(provider="google", model=explicit_gemini), *parsed]

        has_google = bool(self.gemini_api_key and self.gemini_api_key.strip())
        has_groq = bool(self.groq_api_key and self.groq_api_key.strip())

        active: list[LLMCandidate] = []
        seen: set[str] = set()
        for cand in parsed:
            if cand.provider == "google" and not has_google:
                continue
            if cand.provider == "groq" and not has_groq:
                continue
            if cand.key in seen:
                continue
            seen.add(cand.key)
            active.append(cand)

        if not active:
            raise ConfigError("No hay ningún modelo LLM activo en llm_cascade.")
        return active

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
