"""Troko Voice Agent — entry point with --text mode support."""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from collections.abc import Mapping

from troko_agent.agent import TrokoAgent
from troko_agent.config import ConfigError, Settings
from troko_agent.mcp_bridge import MCPBridge


# ── text-mode helpers ───────────────────────────────────────────────────


def _text_input() -> str | None:
    """Read one line from stdin (text mode).  Returns ``None`` on EOF."""
    try:
        return input("Tú: ").strip()
    except EOFError:
        return None


def _text_output(text: str) -> None:
    """Print agent response (text mode)."""
    print(f"Troko: {text}")


def _startup_greeting(failed_servers: Mapping[str, str]) -> str:
    """Greeting, mentioning (by name only) any MCP module that did not start."""
    if not failed_servers:
        return "Listo Julio, ¿qué necesitas?"
    names = list(failed_servers)
    if len(names) == 1:
        who = f"el módulo {names[0]}"
    else:
        who = "los módulos " + ", ".join(names[:-1]) + " y " + names[-1]
    return f"Listo Julio, pero no pude iniciar {who}. ¿Qué necesitas?"


def _cascade_summary(settings: Settings) -> str:
    """Human-readable summary of active providers in the LLM cascade."""
    candidates = settings.resolve_llm_cascade()
    google_count = sum(1 for c in candidates if c.provider == "google")
    groq_count = sum(1 for c in candidates if c.provider == "groq")
    parts: list[str] = []
    if google_count:
        parts.append(f"{google_count} en Google AI Studio")
    if groq_count:
        parts.append(f"{groq_count} en Groq")
    return " + ".join(parts)


# ── main loop ───────────────────────────────────────────────────────────


async def run(*, text_mode: bool = False) -> None:
    """Initialise audio/MCP/LLM pipelines and execute the turn loop."""
    settings = Settings()
    # Built before the audio models load so broken configs fail fast.
    bridge = MCPBridge(settings)
    agent = TrokoAgent(settings, bridge)

    # --- Audio (lazy — skipped in text mode) ----------------------------
    audio = None
    if not text_mode:
        from troko_agent.audio import AudioPipeline

        print("1/3 Cargando audio (Whisper + Piper)...")
        audio = AudioPipeline(settings)
        print("    ✓ Whisper y Piper cargados en RAM")

    # --- MCP + LLM Cascade ----------------------------------------------
    try:
        step = "2/3" if not text_mode else "1/2"
        print(f"{step} Conectando servidores MCP + cascada LLM...")
        await agent.initialize()
        print(f"    ✓ Herramientas MCP mapeadas ({_cascade_summary(settings)})")
        failed_servers = dict(bridge.failed_servers)
        for name, reason in failed_servers.items():
            print(f"    ⚠ {name} no inició: {reason}")

        greeting = _startup_greeting(failed_servers)
        if audio:
            audio.speak_sentences(greeting)
        else:
            _text_output(greeting)

        # --- main loop --------------------------------------------------
        while True:
            # 1. Capture user input
            if audio:
                raw = audio.record_turn()
                if raw.size == 0:
                    continue
                t0 = time.time()
                user_text = audio.transcribe(raw)
                if not user_text:
                    continue
                print(f"Tú ({time.time() - t0:.1f}s STT): {user_text}")
            else:
                user_text = _text_input()
                if user_text is None:
                    print("\nFin de entrada.")
                    break
                if not user_text:
                    continue

            # 2. Exit?
            if any(kw in user_text.lower() for kw in settings.exit_keywords):
                farewell = "Hasta luego Julio."
                if audio:
                    audio.speak_sentences(farewell)
                else:
                    _text_output(farewell)
                break

            # 3. Think (Gemini + MCP)
            t1 = time.time()
            response_text = await agent.process_turn(user_text)
            print(f"  [{time.time() - t1:.1f}s LLM]")

            # 4. Speak / print
            if audio:
                audio.speak_sentences(response_text)
            else:
                _text_output(response_text)

    except KeyboardInterrupt:
        print("\nConversación finalizada.")
    finally:
        await agent.shutdown()


def main() -> None:
    """CLI entry point for ``troko`` / ``python -m troko_agent.main``."""
    parser = argparse.ArgumentParser(
        prog="troko",
        description="Troko Voice Agent — asistente de voz local para VitaOS",
    )
    parser.add_argument(
        "--text",
        action="store_true",
        help="Modo consola (stdin/stdout) sin micrófono ni altavoz.",
    )
    args = parser.parse_args()
    try:
        asyncio.run(run(text_mode=args.text))
    except ConfigError as exc:
        print(f"Error de configuración: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


if __name__ == "__main__":
    main()
