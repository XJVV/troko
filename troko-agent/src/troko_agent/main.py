"""Troko Voice Agent — entry point with --text mode support."""

from __future__ import annotations

import argparse
import asyncio
import time

from troko_agent.agent import TrokoAgent
from troko_agent.config import Settings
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


# ── main loop ───────────────────────────────────────────────────────────


async def run(*, text_mode: bool = False) -> None:
    """Initialise audio/MCP/LLM pipelines and execute the turn loop."""
    settings = Settings()

    # --- Audio (lazy — skipped in text mode) ----------------------------
    audio = None
    if not text_mode:
        from troko_agent.audio import AudioPipeline

        print("1/3 Cargando audio (Whisper + Piper)...")
        audio = AudioPipeline(settings)
        print("    ✓ Whisper y Piper cargados en RAM")

    # --- MCP + Gemini ---------------------------------------------------
    bridge = MCPBridge(settings)
    agent = TrokoAgent(settings, bridge)

    try:
        step = "2/3" if not text_mode else "1/2"
        print(f"{step} Conectando con MCP VitaOS + Gemini...")
        await agent.initialize()
        print("    ✓ Herramientas MCP mapeadas a Gemini")

        greeting = "Listo Julio, ¿qué necesitas?"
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
    asyncio.run(run(text_mode=args.text))


if __name__ == "__main__":
    main()
