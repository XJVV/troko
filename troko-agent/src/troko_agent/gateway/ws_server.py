"""Async WebSocket gateway on 127.0.0.1:8765 for GUI and ESP32-S3 clients."""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import logging
import ssl
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import numpy as np
from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from troko_agent.core.events import (
    AgentState,
    AssistantTextEvent,
    BargeInEvent,
    ConfirmationRequestEvent,
    EventBus,
    StateChangeEvent,
    TrokoEvent,
    now_ms,
)
from troko_agent.gateway.protocol import (
    AUDIO_SAMPLE_RATE,
    STREAM_MIC_IN,
    STREAM_TTS_OUT,
    BargeInMessage,
    ClientRole,
    ConfirmationResponseMessage,
    HelloMessage,
    PingMessage,
    PongMessage,
    ProtocolError,
    UserTextMessage,
    chunk_pcm_frames,
    event_to_json,
    parse_client_message,
    should_deliver_to_role,
    unpack_audio_frame,
)

if TYPE_CHECKING:
    from troko_agent.agent import TrokoAgent
    from troko_agent.config import Settings

logger = logging.getLogger(__name__)


def _is_loopback_host(host: str) -> bool:
    """Return whether a bind host is loopback-only."""
    if host.casefold() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _build_tls_context(certfile: Any, keyfile: Any) -> ssl.SSLContext | None:
    """Build a TLS server context when a certificate/key pair is configured."""
    if certfile is None and keyfile is None:
        return None
    if certfile is None or keyfile is None:
        raise RuntimeError("Configure both WS_TLS_CERTFILE and WS_TLS_KEYFILE for WSS.")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        context.load_cert_chain(certfile=str(certfile), keyfile=str(keyfile))
    except (OSError, ssl.SSLError) as exc:
        raise RuntimeError(f"No se pudo cargar el certificado TLS del Gateway: {exc}") from exc
    return context


@dataclass
class ConnectedClient:
    """One active WebSocket client session."""

    conn: ServerConnection
    role: ClientRole = "gui"
    device_id: str = "anonymous"
    capabilities: list[str] = field(default_factory=list)
    registered: bool = False
    rx_pcm_buffer: bytearray = field(default_factory=bytearray)
    tx_seq: int = 0
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def send_text(self, payload: str) -> None:
        async with self.send_lock:
            await self.conn.send(payload)

    async def send_binary(self, payload: bytes) -> None:
        async with self.send_lock:
            await self.conn.send(payload)


class GatewayServer:
    """Multiplexed WebSocket server routing audio, states, and events via EventBus."""

    def __init__(
        self,
        agent: TrokoAgent,
        settings: Settings,
        *,
        event_bus: EventBus | None = None,
        transcribe_pcm: Callable[[np.ndarray], Awaitable[str]] | None = None,
        synthesize_pcm: Callable[[str], Awaitable[bytes]] | None = None,
    ) -> None:
        self._agent = agent
        self._settings = settings
        self._bus = event_bus or agent.event_bus
        self._transcribe_pcm = transcribe_pcm
        self._synthesize_pcm = synthesize_pcm
        self._server: Server | None = None
        self._clients: dict[ServerConnection, ConnectedClient] = {}
        self._unsubscribe: Callable[[], None] | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._tts_task: asyncio.Task[None] | None = None
        self._tts_abort = asyncio.Event()
        self._turn_lock = asyncio.Lock()
        self._turn_tasks: set[asyncio.Task[None]] = set()

    @property
    def port(self) -> int:
        if self._server is None or not self._server.sockets:
            return self._settings.ws_port
        return int(self._server.sockets[0].getsockname()[1])

    @property
    def clients(self) -> list[ConnectedClient]:
        return list(self._clients.values())

    async def start(self) -> None:
        """Start the WebSocket server and subscribe to EventBus broadcasts."""
        if self._server is not None:
            return
        configured_tokens = [
            token
            for token in (self._settings.ws_gui_token, self._settings.ws_hardware_token)
            if token
        ]
        if not configured_tokens:
            raise RuntimeError(
                "WebSocket authentication is required: configure WS_GUI_TOKEN and/or WS_HARDWARE_TOKEN."
            )
        if any(len(token) < 32 for token in configured_tokens):
            raise RuntimeError("WebSocket authentication tokens must contain at least 32 characters.")
        tls_context = _build_tls_context(
            self._settings.ws_tls_certfile, self._settings.ws_tls_keyfile
        )
        if not _is_loopback_host(self._settings.ws_host) and tls_context is None:
            raise RuntimeError(
                "El Gateway no puede exponerse en una interfaz externa sin TLS. "
                "Configura WS_TLS_CERTFILE y WS_TLS_KEYFILE, o usa un proxy TLS "
                "y mantén WS_HOST en 127.0.0.1."
            )

        self._unsubscribe = self._bus.subscribe_all(self._on_event)
        self._server = await serve(
            self._handle_connection,
            self._settings.ws_host,
            self._settings.ws_port,
            ssl=tls_context,
        )
        interval = self._settings.ws_heartbeat_interval
        if interval > 0:
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(interval))
        scheme = "wss" if tls_context else "ws"
        logger.info(
            "WebSocket Gateway listening on %s://%s:%d",
            scheme,
            self._settings.ws_host,
            self.port,
        )

    async def stop(self) -> None:
        """Stop heartbeat, active turns/TTS streams, EventBus subscription, and server."""
        self._cancel_tts()
        for task in list(self._turn_tasks):
            task.cancel()
        if self._turn_tasks:
            await asyncio.gather(*self._turn_tasks, return_exceptions=True)
            self._turn_tasks.clear()
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                pass
            self._heartbeat_task = None
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        for client in list(self._clients.values()):
            try:
                await client.conn.close()
            except Exception:  # noqa: BLE001
                pass
        self._clients.clear()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    # ── EventBus -> WebSocket broadcast ─────────────────────────────────

    async def _on_event(self, event: TrokoEvent) -> None:
        wire = event_to_json(event)
        dead: list[ServerConnection] = []
        for conn, client in list(self._clients.items()):
            if not client.registered:
                continue
            if not should_deliver_to_role(client.role, event.type):
                continue
            try:
                await client.send_text(wire)
            except ConnectionClosed:
                dead.append(conn)
            except Exception:  # noqa: BLE001
                logger.exception("Failed sending %s to client %s", event.type, client.device_id)
                dead.append(conn)

        for conn in dead:
            self._clients.pop(conn, None)

        if isinstance(event, AssistantTextEvent) and self._synthesize_pcm is not None:
            has_audio_hw = any(
                c.registered and c.role == "hardware" and "audio_out_16k" in c.capabilities
                for c in self._clients.values()
            )
            if has_audio_hw and event.text.strip():
                self._start_tts_stream(event.text)

    def _cancel_tts(self) -> None:
        self._tts_abort.set()
        if self._tts_task is not None and not self._tts_task.done():
            self._tts_task.cancel()

    def _start_tts_stream(self, text: str) -> None:
        self._cancel_tts()
        self._tts_abort = asyncio.Event()
        self._tts_task = asyncio.create_task(self._stream_tts_audio(text))

    async def _stream_tts_audio(self, text: str) -> None:
        assert self._synthesize_pcm is not None
        try:
            await self._agent.state_machine.transition(AgentState.SPEAKING)
            pcm_bytes = await self._synthesize_pcm(text)
            if self._tts_abort.is_set() or not pcm_bytes:
                return

            targets = [
                c
                for c in self._clients.values()
                if c.registered and c.role == "hardware" and "audio_out_16k" in c.capabilities
            ]
            if not targets:
                return

            for client in targets:
                frames = chunk_pcm_frames(
                    pcm_bytes, stream_type=STREAM_TTS_OUT, start_seq=client.tx_seq
                )
                for frame in frames:
                    if self._tts_abort.is_set():
                        return
                    await client.send_binary(frame)
                    client.tx_seq = (client.tx_seq + 1) & 0xFFFF
                    await asyncio.sleep(0)
        except asyncio.CancelledError:
            return
        except Exception:  # noqa: BLE001
            logger.exception("TTS WebSocket stream failed")
        finally:
            if not self._tts_abort.is_set():
                target_state = (
                    AgentState.AWAITING_CONFIRMATION
                    if self._agent.state_machine.has_pending
                    else AgentState.IDLE
                )
                await self._agent.state_machine.transition(target_state)

    # ── Heartbeat ───────────────────────────────────────────────────────

    async def _heartbeat_loop(self, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            ping_json = event_to_json(PingMessage(ts_ms=now_ms()))
            for conn, client in list(self._clients.items()):
                if not client.registered:
                    continue
                try:
                    await client.send_text(ping_json)
                except ConnectionClosed:
                    self._clients.pop(conn, None)
                except Exception:  # noqa: BLE001
                    self._clients.pop(conn, None)

    # ── Client connection handler ───────────────────────────────────────

    async def _dispatch_wire_message(
        self, client: ConnectedClient, message: bytes | str
    ) -> None:
        if isinstance(message, bytes):
            await self._handle_binary(client, message)
        elif isinstance(message, str):
            await self._handle_text(client, message)

    async def _handle_connection(self, conn: ServerConnection) -> None:
        client = ConnectedClient(conn=conn)
        timeout = float(getattr(self, "_hello_timeout_seconds", 10.0))
        try:
            ait = aiter(conn)
            deadline = asyncio.get_running_loop().time() + timeout
            while not client.registered:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    close_fn = getattr(conn, "close", None)
                    if callable(close_fn):
                        await close_fn(4401, "hello timeout")
                    return
                try:
                    first_msg = await asyncio.wait_for(anext(ait), timeout=remaining)
                except StopAsyncIteration:
                    return
                except TimeoutError:
                    close_fn = getattr(conn, "close", None)
                    if callable(close_fn):
                        await close_fn(4401, "hello timeout")
                    return
                await self._dispatch_wire_message(client, first_msg)
            async for message in ait:
                await self._dispatch_wire_message(client, message)
        except ConnectionClosed:
            pass
        finally:
            self._clients.pop(conn, None)

    def _history_snapshot_messages(self, *, limit: int = 50) -> list[dict[str, str]]:
        history = getattr(self._agent, "history", None)
        raw_messages = list(getattr(history, "messages", ()) or ())
        out: list[dict[str, str]] = []
        for msg in raw_messages[-max(1, min(limit, 200)):]:
            role = getattr(msg, "role", "")
            raw_text = getattr(msg, "content", None)
            if raw_text is None:
                raw_text = getattr(msg, "text", None)
            text = str(raw_text or "").strip()
            if role in {"user", "assistant"} and text:
                out.append(
                    {
                        "role": role,
                        "text": text,
                        "model": str(getattr(msg, "provider_model", None) or ""),
                    }
                )
        return out

    async def _send_history_snapshot(
        self, client: ConnectedClient, *, limit: int = 50
    ) -> None:
        from troko_agent.core.events import HistorySnapshotEvent

        if not should_deliver_to_role(client.role, "history_snapshot"):
            return
        hist_evt = HistorySnapshotEvent(
            messages=self._history_snapshot_messages(limit=limit)
        )
        await client.send_text(event_to_json(hist_evt))

    async def _send_snapshot(self, client: ConnectedClient) -> None:
        state_evt = StateChangeEvent.from_state(self._agent.state)
        if should_deliver_to_role(client.role, state_evt.type):
            await client.send_text(event_to_json(state_evt))
        pending = self._agent.state_machine.pending
        if pending is not None and pending.calls:
            conf_evt = ConfirmationRequestEvent(
                action_id=pending.action_id,
                prompt_text=pending.prompt_text,
                risk_level=pending.risk_level,
                targets=list(pending.targets),
            )
            if should_deliver_to_role(client.role, conf_evt.type):
                await client.send_text(event_to_json(conf_evt))
        if "history_sync" in getattr(client, "capabilities", ()):
            await self._send_history_snapshot(client)

    async def _handle_text(self, client: ConnectedClient, raw: str) -> None:
        try:
            msg = parse_client_message(raw)
        except ProtocolError as exc:
            if not client.registered:
                await client.conn.close(code=4400, reason="Invalid authentication handshake")
                return
            logger.warning("Ignoring invalid WS JSON from %s: %s", client.device_id, exc)
            return

        if not client.registered:
            if not isinstance(msg, HelloMessage):
                await client.conn.close(code=4401, reason="Authentication required")
                return
            expected_token = (
                self._settings.ws_hardware_token
                if msg.role == "hardware"
                else self._settings.ws_gui_token
            )
            if expected_token is None or not hmac.compare_digest(msg.token.encode("utf-8"), expected_token.encode("utf-8")):
                await client.conn.close(code=4403, reason="Invalid credentials")
                return
        elif isinstance(msg, HelloMessage):
            await client.conn.close(code=4400, reason="Client is already authenticated")
            return

        if isinstance(msg, HelloMessage):
            client.role = msg.role
            client.device_id = msg.device_id
            client.capabilities = list(msg.capabilities)
            client.registered = True
            self._clients[client.conn] = client
            await self._send_snapshot(client)
            return

        if isinstance(msg, PingMessage):
            await client.send_text(event_to_json(PongMessage(ts_ms=msg.ts_ms)))
            return

        if isinstance(msg, PongMessage):
            return

        if isinstance(msg, BargeInMessage):
            await self._trigger_barge_in(client, msg.reason)
            return

        if isinstance(msg, ConfirmationResponseMessage):
            self._spawn_turn(
                self._agent.resolve_confirmation(msg.action_id, msg.decision, msg.source)
            )
            return

        from troko_agent.gateway.protocol import GetHistoryMessage

        if isinstance(msg, GetHistoryMessage):
            await self._send_history_snapshot(client, limit=msg.limit)
            return

        if isinstance(msg, UserTextMessage):
            self._spawn_turn(self._run_client_turn(client, msg.text))

    async def _run_client_turn(self, client: ConnectedClient, text: str) -> None:
        from troko_agent.core.events import ErrorEvent

        try:
            await self._agent.process_turn(text)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Error procesando turno remoto (%s)", client.role)
            err_evt = ErrorEvent(
                code="turn_failed",
                message="Error procesando la solicitud en el servidor.",
                recoverable=True,
            )
            if should_deliver_to_role(client.role, err_evt.type):
                await client.send_text(event_to_json(err_evt))
            raise exc

    def _spawn_turn(self, coro: Awaitable[Any]) -> None:
        async def _guarded() -> None:
            async with self._turn_lock:
                await coro

        task = asyncio.create_task(_guarded())
        self._turn_tasks.add(task)
        task.add_done_callback(self._turn_tasks.discard)

    async def _trigger_barge_in(
        self, client: ConnectedClient, reason: Any = "voice_detected"
    ) -> None:
        self._cancel_tts()
        client.rx_pcm_buffer.clear()
        await self._bus.publish(BargeInEvent(reason=reason))
        await self._agent.state_machine.transition(AgentState.LISTENING)

    async def _handle_binary(self, client: ConnectedClient, data: bytes) -> None:
        if not client.registered:
            await client.conn.close(code=4401, reason="Authentication required")
            return
        try:
            frame = unpack_audio_frame(data)
        except ProtocolError as exc:
            logger.warning("Ignoring invalid WS binary frame: %s", exc)
            return

        if frame.stream_type != STREAM_MIC_IN:
            return

        if frame.is_barge_in:
            await self._trigger_barge_in(client, "voice_detected")

        if frame.is_bos:
            client.rx_pcm_buffer.clear()
            await self._agent.state_machine.transition(AgentState.LISTENING)

        if frame.payload:
            max_buffer_bytes = (
                max(1, self._settings.max_record_seconds) * AUDIO_SAMPLE_RATE * 2
            )
            if len(client.rx_pcm_buffer) + len(frame.payload) > max_buffer_bytes:
                client.rx_pcm_buffer.clear()
                await client.conn.close(
                    code=4409, reason="Audio utterance exceeds the configured limit"
                )
                return
            client.rx_pcm_buffer.extend(frame.payload)

        if frame.is_eos:
            pcm_bytes = bytes(client.rx_pcm_buffer)
            client.rx_pcm_buffer.clear()
            self._spawn_turn(self._process_audio_utterance(pcm_bytes))

    async def _process_audio_utterance(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes or self._transcribe_pcm is None:
            await self._agent.handle_silence_timeout()
            return

        # Truncate trailing odd byte if any before viewing as int16 LE.
        even_len = len(pcm_bytes) - (len(pcm_bytes) % 2)
        if even_len <= 0:
            await self._agent.handle_silence_timeout()
            return

        samples_i16 = np.frombuffer(pcm_bytes[:even_len], dtype="<i2")
        audio_f32 = samples_i16.astype(np.float32) / 32768.0

        await self._agent.state_machine.transition(AgentState.TRANSCRIBING)
        try:
            transcript = await self._transcribe_pcm(audio_f32)
        except Exception:  # noqa: BLE001
            logger.exception("WS STT failed")
            await self._agent.handle_silence_timeout()
            return

        if not transcript or not transcript.strip():
            await self._agent.handle_silence_timeout()
            return

        await self._agent.process_turn(transcript)
