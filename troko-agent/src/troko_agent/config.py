"""Troko Agent configuration — all settings from .env / environment."""

from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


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

    # --- MCP VitaOS bridge ----------------------------------------------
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
