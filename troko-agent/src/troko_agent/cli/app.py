"""Troko Voice & Text CLI + Gateway runner decoupled via EventBus."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import ipaddress
import logging
import secrets
import ssl
import sys
import time
from collections.abc import Mapping

from troko_agent.agent import TrokoAgent
from troko_agent.config import ConfigError, Settings
from troko_agent.core.events import AgentState, EventBus
from troko_agent.gateway.ws_server import GatewayServer
from troko_agent.mcp.registry import ToolRegistry
from troko_agent.security.redaction import RedactingLogFilter


def _text_input() -> str | None:
    """Read one line from stdin (text mode). Returns ``None`` on EOF."""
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


def _tools_summary(registry: ToolRegistry) -> str:
    """Accurate summary of discovered MCP tools per server."""
    counts = getattr(registry, "server_tool_counts", None)
    if not isinstance(counts, Mapping) or not counts:
        return "0 herramientas"
    total = sum(counts.values())
    breakdown = ", ".join(f"{name}={count}" for name, count in counts.items())
    return f"{total} herramientas: {breakdown}"


def _is_loopback_host(host: str) -> bool:
    if host.casefold() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _ensure_client_token(settings: Settings, attr: str, label: str) -> str:
    """Return configured token or mint an ephemeral session token on loopback."""
    existing = getattr(settings, attr, None)
    if isinstance(existing, str) and existing.strip():
        return existing.strip()
    if not _is_loopback_host(settings.ws_host):
        raise ConfigError(
            f"{label} requiere {attr.upper()} configurado cuando ws_host no es loopback."
        )
    token = secrets.token_urlsafe(32)
    setattr(settings, attr, token)
    return token


def _install_log_redaction() -> None:
    root_logger = logging.getLogger("troko_agent")
    if not any(isinstance(f, RedactingLogFilter) for f in root_logger.filters):
        root_logger.addFilter(RedactingLogFilter())


async def run(
    *,
    text_mode: bool = False,
    serve_mode: bool = False,
    enable_ws: bool = True,
    gui_mode: bool = False,
    hardware_sim: bool = False,
) -> None:
    """Initialise EventBus, MCP registry, LLM cascade, gateway, and CLI loop."""
    _install_log_redaction()
    if (gui_mode or hardware_sim) and not (enable_ws or serve_mode):
        raise ConfigError(
            "Los modos --gui y --hardware-sim requieren el gateway WebSocket activo (no uses --no-ws)."
        )

    settings = Settings()
    bus = EventBus()
    bridge = ToolRegistry(settings, event_bus=bus)
    agent = TrokoAgent(settings, bridge, event_bus=bus)

    gui_token = _ensure_client_token(settings, "ws_gui_token", "--gui") if gui_mode else None
    hw_token = (
        _ensure_client_token(settings, "ws_hardware_token", "--hardware-sim")
        if hardware_sim
        else None
    )

    audio = None
    if not text_mode:
        from troko_agent.audio.pipeline import AudioPipeline

        print("1/3 Cargando audio (Whisper + Piper)...")
        audio = AudioPipeline(settings)
        print("    ✓ Whisper y Piper cargados en RAM")

    gateway: GatewayServer | None = None
    if enable_ws or serve_mode:
        transcribe_cb = (
            (lambda pcm: asyncio.to_thread(audio.transcribe, pcm)) if audio is not None else None
        )
        synth_cb = (
            (lambda txt: asyncio.to_thread(audio.synthesize_pcm_16k, txt))
            if audio is not None
            else None
        )
        gateway = GatewayServer(
            agent,
            settings,
            event_bus=bus,
            transcribe_pcm=transcribe_cb,
            synthesize_pcm=synth_cb,
        )

    gui_controller = None
    gui_http_server = None
    hw_simulator = None

    try:
        step = "2/3" if not text_mode else "1/2"
        print(f"{step} Conectando servidores MCP + cascada LLM...")
        await agent.initialize()
        print(f"    ✓ Herramientas MCP mapeadas ({_tools_summary(bridge)})")
        print(f"    ✓ Cascada LLM activa ({_cascade_summary(settings)})")
        failed_servers = dict(bridge.failed_servers)
        for name, reason in failed_servers.items():
            print(f"    ⚠ {name} no inició: {reason}")

        if gateway is not None:
            try:
                await gateway.start()
                scheme = "wss" if settings.ws_tls_certfile and settings.ws_tls_keyfile else "ws"
                ws_url = f"{scheme}://{settings.ws_host}:{gateway.port}"
                print(f"    ✓ Gateway WebSocket escuchando en {ws_url}")
            except OSError as exc:
                if serve_mode or gui_mode or hardware_sim:
                    raise
                print(f"    ⚠ Gateway WebSocket no pudo iniciar: {exc}")
                gateway = None
                ws_url = ""
        else:
            ws_url = ""

        if gateway is not None and (gui_mode or hardware_sim):
            client_ssl = None
            if settings.ws_tls_certfile:
                client_ssl = ssl.create_default_context(cafile=str(settings.ws_tls_certfile))
            if gui_mode and gui_token:
                from troko_agent.clients.gui import GuiClientController, LocalGuiHttpServer

                gui_controller = GuiClientController(
                    ws_url, token=gui_token, ssl_context=client_ssl
                )
                await gui_controller.start()
                await gui_controller.wait_until_connected(timeout=5.0)
                gui_http_server = LocalGuiHttpServer(gui_controller, host="127.0.0.1", port=0)
                await gui_http_server.start()
                print(f"    ✓ GUI Web disponible en {gui_http_server.url}")
            if hardware_sim and hw_token:
                from troko_agent.clients.hardware import HardwareSimulator

                hw_simulator = HardwareSimulator(ws_url, token=hw_token, ssl_context=client_ssl)
                await hw_simulator.start()
                await hw_simulator.wait_until_connected(timeout=5.0)
                snap = hw_simulator.snapshot()
                print(
                    f"    ✓ Simulador ESP32-S3 conectado ({snap['device_id']}, "
                    f"OLED={snap['oled_expression']}, LED={snap['led_pattern']})"
                )

        if serve_mode:
            print("Modo servidor WebSocket activo. Ctrl+C para salir.")
            while True:
                await asyncio.sleep(3600)

        greeting = _startup_greeting(failed_servers)
        if audio:
            await agent.state_machine.transition(AgentState.SPEAKING)
            await asyncio.to_thread(audio.speak_sentences, greeting)
            await agent.state_machine.transition(AgentState.IDLE)
        else:
            _text_output(greeting)

        while True:
            if audio:
                await agent.state_machine.transition(AgentState.LISTENING)
                raw = await asyncio.to_thread(audio.record_turn)
                if raw.size == 0:
                    await agent.handle_silence_timeout()
                    continue
                t0 = time.time()
                await agent.state_machine.transition(AgentState.TRANSCRIBING)
                user_text = await asyncio.to_thread(audio.transcribe, raw)
                if not user_text:
                    await agent.handle_silence_timeout()
                    continue
                print(f"Tú ({time.time() - t0:.1f}s STT): {user_text}")
            else:
                user_text = await asyncio.to_thread(_text_input)
                if user_text is None:
                    print("\nFin de entrada.")
                    break
                if not user_text:
                    continue

            if user_text.strip().lower() == "/estado":
                pending_note = (
                    f" | confirmación pendiente: {agent.state_machine.pending.action_id}"
                    if agent.state_machine.has_pending and agent.state_machine.pending is not None
                    else ""
                )
                _text_output(f"Estado actual: {agent.state.value}{pending_note}")
                continue

            if any(kw in user_text.lower() for kw in settings.exit_keywords):
                farewell = "Hasta luego Julio."
                if audio:
                    await agent.state_machine.transition(AgentState.SPEAKING)
                    await asyncio.to_thread(audio.speak_sentences, farewell)
                    await agent.state_machine.transition(AgentState.IDLE)
                else:
                    _text_output(farewell)
                break

            t1 = time.time()
            response_text = await agent.process_turn(user_text)
            if not response_text:
                continue
            print(f"  [{time.time() - t1:.1f}s LLM]")

            if audio:
                await agent.state_machine.transition(AgentState.SPEAKING)
                await asyncio.to_thread(audio.speak_sentences, response_text)
                next_state = (
                    AgentState.AWAITING_CONFIRMATION
                    if agent.state_machine.has_pending
                    else AgentState.IDLE
                )
                await agent.state_machine.transition(next_state)
            else:
                _text_output(response_text)

    except KeyboardInterrupt:
        print("\nConversación finalizada.")
    finally:
        if gui_http_server is not None:
            with contextlib.suppress(Exception):
                await gui_http_server.stop()
        if gui_controller is not None:
            with contextlib.suppress(Exception):
                await gui_controller.stop()
        if hw_simulator is not None:
            with contextlib.suppress(Exception):
                await hw_simulator.stop()
        if gateway is not None:
            await gateway.stop()
        await agent.shutdown()


def main() -> None:
    """CLI entry point for ``troko`` / ``python -m troko_agent.main``."""
    parser = argparse.ArgumentParser(
        prog="troko",
        description="Troko Voice Agent — asistente de voz local para VitaOS y Troko Desk",
    )
    parser.add_argument(
        "--text",
        action="store_true",
        help="Modo consola (stdin/stdout) sin micrófono ni altavoz.",
    )
    parser.add_argument(
        "--serve",
        action="store_true",
        help="Modo gateway WebSocket headless para GUI y ESP32-S3 (ws://127.0.0.1:8765).",
    )
    parser.add_argument(
        "--no-ws",
        action="store_true",
        help="Desactiva el servidor WebSocket en modo CLI.",
    )
    parser.add_argument(
        "--gui",
        action="store_true",
        help="Inicia la interfaz web local conectada al gateway WebSocket.",
    )
    parser.add_argument(
        "--hardware-sim",
        action="store_true",
        help="Inicia un cliente simulado del módulo ESP32-S3 Desk conectado al gateway.",
    )
    args = parser.parse_args()
    run_kwargs: dict[str, bool] = {
        "text_mode": args.text,
        "serve_mode": args.serve,
        "enable_ws": not args.no_ws,
    }
    if args.gui:
        run_kwargs["gui_mode"] = True
    if args.hardware_sim:
        run_kwargs["hardware_sim"] = True
    try:
        asyncio.run(run(**run_kwargs))
    except ConfigError as exc:
        print(f"Error de configuración: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


if __name__ == "__main__":
    main()
