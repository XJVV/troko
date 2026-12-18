"""Shared async WebSocket client implementing troko_agent.gateway.protocol."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import ssl
import time
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed

from troko_agent.gateway.protocol import (
    FLAG_BOS,
    FLAG_EOS,
    STREAM_MIC_IN,
    STREAM_TTS_OUT,
    AudioFrame,
    BargeInMessage,
    ClientRole,
    ConfirmationResponseMessage,
    GetHistoryMessage,
    HelloMessage,
    PingMessage,
    PongMessage,
    UserTextMessage,
    chunk_pcm_frames,
    unpack_audio_frame,
)

logger = logging.getLogger(__name__)

EventCallback = Callable[[dict[str, Any]], Awaitable[None] | None]
AudioFrameCallback = Callable[[AudioFrame], Awaitable[None] | None]
AudioUtteranceCallback = Callable[[int, bytes], Awaitable[None] | None]

AUTH_CLOSE_CODES = frozenset({4400, 4401, 4403})


async def _maybe_await(result: Awaitable[None] | None) -> None:
    if result is not None:
        await result


class TrokoWSClient:
    """Reconnecting WebSocket client shared by GUI and hardware clients."""

    def __init__(
        self,
        url: str,
        *,
        role: ClientRole,
        device_id: str,
        token: str,
        capabilities: list[str] | None = None,
        ssl_context: ssl.SSLContext | None = None,
        ping_interval: float = 20.0,
        reconnect_min_delay: float = 0.25,
        reconnect_max_delay: float = 10.0,
        on_event: EventCallback | None = None,
        on_connection_change: Callable[[str], Awaitable[None] | None] | None = None,
        on_audio_frame: AudioFrameCallback | None = None,
        on_audio_utterance: AudioUtteranceCallback | None = None,
    ) -> None:
        self.url = url
        self.role: ClientRole = role
        self.device_id = device_id
        self._token = token
        self.capabilities = list(capabilities or [])
        self._ssl_context = ssl_context
        self._ping_interval = max(1.0, ping_interval)
        self._reconnect_min_delay = max(0.05, reconnect_min_delay)
        self._reconnect_max_delay = max(self._reconnect_min_delay, reconnect_max_delay)

        self.on_event = on_event
        self.on_connection_change = on_connection_change
        self.on_audio_frame = on_audio_frame
        self.on_audio_utterance = on_audio_utterance

        self.connection_state: str = "disconnected"
        self.reconnect_count: int = 0
        self.heartbeat_count: int = 0
        self.last_close_code: int | None = None
        self.last_error: str | None = None

        self._ws: Any = None
        self._send_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        self._connected_event = asyncio.Event()
        self._runner_task: asyncio.Task[None] | None = None
        self._tx_seq: int = 0
        self._tts_buffer = bytearray()
        self._tts_active = False

    @property
    def is_connected(self) -> bool:
        return self._ws is not None and self.connection_state == "connected"

    async def start(self) -> None:
        """Start background WebSocket connection + reconnection loop."""
        if self._runner_task is not None and not self._runner_task.done():
            return
        self._stop_event.clear()
        self._runner_task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        """Stop client cleanly and close active socket."""
        self._stop_event.set()
        ws = self._ws
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()
        if self._runner_task is not None:
            self._runner_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._runner_task
            self._runner_task = None
        self._ws = None
        self._connected_event.clear()
        await self._set_connection_state("disconnected")

    async def wait_until_connected(self, timeout: float = 5.0) -> bool:
        """Wait for an active authenticated session or return False on timeout/auth rejection."""
        deadline = time.monotonic() + max(0.05, timeout)
        while not self._stop_event.is_set():
            if self._connected_event.is_set():
                return True
            if self.connection_state == "auth_failed":
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._connected_event.wait(), timeout=min(0.1, remaining))
        return self._connected_event.is_set()

    async def send_model(self, msg: BaseModel) -> None:
        """Serialize and send a Pydantic client protocol message."""
        ws = self._ws
        if ws is None or self.connection_state != "connected":
            raise ConnectionError("WebSocket client is not connected")
        payload = msg.model_dump_json()
        async with self._send_lock:
            await ws.send(payload)

    async def send_text(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned:
            raise ValueError("El texto no puede estar vacío")
        await self.send_model(UserTextMessage(text=cleaned))

    async def send_confirmation(
        self,
        action_id: str,
        approved: bool,
        *,
        source: str = "gui",
    ) -> None:
        decision = "approve" if approved else "reject"
        msg = ConfirmationResponseMessage(
            action_id=action_id,
            decision=decision,
            source="hardware_button" if (self.role == "hardware" or source == "hardware_button") else "gui",
        )
        await self.send_model(msg)

    async def send_barge_in(self, reason: str = "button_press") -> None:
        resolved = "voice_detected" if reason == "voice_detected" else "button_press"
        self.discard_tts_buffer()
        await self.send_model(BargeInMessage(reason=resolved))

    async def request_history(self, *, limit: int = 50) -> None:
        await self.send_model(GetHistoryMessage(limit=limit))

    async def send_audio_utterance(
        self,
        pcm_bytes: bytes,
        *,
        stream_type: int = STREAM_MIC_IN,
        barge_in: bool = False,
    ) -> int:
        """Chunk PCM audio bytes into protocol frames and send over binary WebSocket frames."""
        ws = self._ws
        if ws is None or self.connection_state != "connected":
            raise ConnectionError("WebSocket client is not connected")
        frames = chunk_pcm_frames(
            pcm_bytes,
            stream_type=stream_type,
            start_seq=self._tx_seq,
            bos=True,
            eos=True,
            barge_in=barge_in,
        )
        async with self._send_lock:
            for frame in frames:
                await ws.send(frame)
        self._tx_seq = (self._tx_seq + len(frames)) & 0xFFFF
        return len(frames)

    def discard_tts_buffer(self) -> None:
        self._tts_buffer.clear()
        self._tts_active = False

    async def _set_connection_state(self, state: str) -> None:
        self.connection_state = state
        await _maybe_await(self.on_connection_change(state) if self.on_connection_change else None)

    async def _emit_event(self, evt: dict[str, Any]) -> None:
        if self.on_event is not None:
            await _maybe_await(self.on_event(evt))

    async def _run_loop(self) -> None:
        delay = self._reconnect_min_delay
        first_attempt = True
        while not self._stop_event.is_set():
            await self._set_connection_state("connecting" if first_attempt else "reconnecting")
            first_attempt = False
            try:
                connect_kwargs: dict[str, Any] = {}
                if self._ssl_context is not None:
                    connect_kwargs["ssl"] = self._ssl_context
                async with ws_connect(self.url, **connect_kwargs) as ws:
                    self._ws = ws
                    self.last_close_code = None
                    self.last_error = None
                    hello = HelloMessage(
                        role=self.role,
                        token=self._token,
                        device_id=self.device_id,
                        capabilities=self.capabilities,
                    )
                    await ws.send(hello.model_dump_json())

                    ping_task: asyncio.Task[None] | None = None
                    authed = False
                    try:
                        async for raw in ws:
                            if not authed:
                                authed = True
                                await self._set_connection_state("connected")
                                self._connected_event.set()
                                delay = self._reconnect_min_delay
                                ping_task = asyncio.create_task(self._heartbeat_loop(ws))
                            await self._handle_wire_message(ws, raw)
                    finally:
                        if ping_task is not None:
                            ping_task.cancel()
                            with contextlib.suppress(asyncio.CancelledError, Exception):
                                await ping_task
            except ConnectionClosed as exc:
                close_code = exc.rcvd.code if exc.rcvd is not None else None
                close_reason = exc.rcvd.reason if exc.rcvd is not None else ""
                self.last_close_code = close_code
                if close_code in AUTH_CLOSE_CODES:
                    self.last_error = close_reason or f"Authentication rejected ({close_code})"
                    self._ws = None
                    self._connected_event.clear()
                    await self._set_connection_state("auth_failed")
                    await self._emit_event(
                        {
                            "type": "error",
                            "code": "auth_rejected",
                            "message": self.last_error,
                            "recoverable": False,
                        }
                    )
                    return
                self.last_error = f"Conexión cerrada ({close_code})"
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc) or exc.__class__.__name__
            finally:
                self._ws = None
                self._connected_event.clear()

            if self._stop_event.is_set():
                break
            self.reconnect_count += 1
            await asyncio.sleep(delay)
            delay = min(self._reconnect_max_delay, delay * 2)

    async def _heartbeat_loop(self, ws: Any) -> None:
        while not self._stop_event.is_set():
            await asyncio.sleep(self._ping_interval)
            ping = PingMessage(ts_ms=int(time.time() * 1000))
            async with self._send_lock:
                await ws.send(ping.model_dump_json())

    async def _handle_wire_message(self, ws: Any, raw: bytes | str) -> None:
        if isinstance(raw, bytes):
            frame = unpack_audio_frame(raw)
            if self.on_audio_frame is not None:
                await _maybe_await(self.on_audio_frame(frame))
            if frame.stream_type == STREAM_TTS_OUT:
                if frame.flags & FLAG_BOS:
                    self._tts_buffer.clear()
                    self._tts_active = True
                if self._tts_active and frame.payload:
                    self._tts_buffer.extend(frame.payload)
                if frame.flags & FLAG_EOS:
                    audio = bytes(self._tts_buffer)
                    self._tts_buffer.clear()
                    self._tts_active = False
                    if self.on_audio_utterance is not None and audio:
                        await _maybe_await(self.on_audio_utterance(frame.stream_type, audio))
            return

        data = json.loads(raw)
        if not isinstance(data, dict):
            return
        evt_type = data.get("type")
        if evt_type == "ping":
            pong = PongMessage(ts_ms=int(data.get("ts_ms") or time.time() * 1000))
            async with self._send_lock:
                await ws.send(pong.model_dump_json())
            self.heartbeat_count += 1
            return
        if evt_type == "pong":
            self.heartbeat_count += 1
            return
        await self._emit_event(data)
