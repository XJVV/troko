"""ESP32-S3 hardware desk software client and simulator (physical hardware excluded)."""

from __future__ import annotations

import contextlib
import math
import ssl
import struct
import time
from dataclasses import asdict, dataclass
from typing import Any

from troko_agent.clients.ws_client import TrokoWSClient
from troko_agent.core.events import VISUAL_METADATA, AgentState
from troko_agent.gateway.protocol import AUDIO_SAMPLE_RATE, STREAM_MIC_IN, AudioFrame

_LED_PATTERN_RGB: dict[str, tuple[int, int, int]] = {
    "breathing_soft": (40, 90, 140),
    "pulse_cyan": (0, 210, 255),
    "spin_blue": (40, 120, 255),
    "chase_amber": (255, 175, 0),
    "pulse_purple": (175, 70, 255),
    "blink_yellow": (255, 220, 0),
    "wave_green": (40, 220, 110),
    "flash_red": (255, 50, 50),
}


@dataclass
class HardwareTelemetry:
    """Observable telemetry exported by the ESP32-S3 hardware desk client software."""

    device_id: str
    firmware_version: str = "troko-hw-client-1.0.0"
    protocol_version: int = 1
    connection_state: str = "disconnected"
    agent_state: str = AgentState.IDLE.value
    oled_expression: str = VISUAL_METADATA[AgentState.IDLE][0]
    led_pattern: str = VISUAL_METADATA[AgentState.IDLE][1]
    led_rgb: tuple[int, int, int] = _LED_PATTERN_RGB["breathing_soft"]
    pending_action_id: str | None = None
    pending_prompt: str | None = None
    pending_risk: str | None = None
    mic_frames_sent: int = 0
    tts_frames_received: int = 0
    tts_bytes_received: int = 0
    tts_utterances_received: int = 0
    heartbeat_count: int = 0
    reconnect_count: int = 0
    last_error: str | None = None
    last_updated_ts: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def synthesize_pcm_tone(
    *,
    duration_ms: int = 200,
    freq_hz: float = 440.0,
    amplitude: int = 4000,
    sample_rate: int = AUDIO_SAMPLE_RATE,
) -> bytes:
    """Generate deterministic 16-bit mono PCM audio for software simulator testing."""
    num_samples = max(1, int(sample_rate * duration_ms / 1000))
    samples = [
        int(amplitude * math.sin(2.0 * math.pi * freq_hz * idx / sample_rate))
        for idx in range(num_samples)
    ]
    return struct.pack(f"<{len(samples)}h", *samples)


class HardwareDeskClient:
    """Production client protocol driver for ESP32-S3 Troko Desk firmware/bridge."""

    def __init__(
        self,
        ws_url: str,
        *,
        token: str,
        device_id: str = "esp32s3-desk-01",
        ssl_context: ssl.SSLContext | None = None,
        reconnect_min_delay: float = 0.2,
    ) -> None:
        self.telemetry = HardwareTelemetry(device_id=device_id)
        self.received_tts_utterances: list[bytes] = []
        self._ws = TrokoWSClient(
            ws_url,
            role="hardware",
            device_id=device_id,
            token=token,
            capabilities=[
                "audio_in_16k",
                "audio_out_16k",
                "oled_128x64",
                "ws2812_16",
                "button_confirm",
                "error_events",
            ],
            ssl_context=ssl_context,
            reconnect_min_delay=reconnect_min_delay,
            on_event=self._on_event,
            on_connection_change=self._on_connection_change,
            on_audio_frame=self._on_audio_frame,
            on_audio_utterance=self._on_audio_utterance,
        )

    @property
    def is_connected(self) -> bool:
        return self._ws.is_connected

    async def start(self) -> None:
        await self._ws.start()

    async def stop(self) -> None:
        await self._ws.stop()

    async def wait_until_connected(self, timeout: float = 5.0) -> bool:
        return await self._ws.wait_until_connected(timeout=timeout)

    async def press_confirm_button(self) -> bool:
        """Simulate/forward hardware physical confirm button press."""
        aid = self.telemetry.pending_action_id
        if not aid:
            return False
        await self._ws.send_confirmation(aid, True, source="hardware_button")
        return True

    async def press_reject_button(self) -> bool:
        """Simulate/forward hardware physical reject button press."""
        aid = self.telemetry.pending_action_id
        if not aid:
            return False
        await self._ws.send_confirmation(aid, False, source="hardware_button")
        return True

    async def press_barge_in_button(self) -> None:
        """Stop local audio buffer immediately and emit barge_in button_press."""
        await self._ws.send_barge_in(reason="button_press")

    async def send_pcm_audio(self, pcm_bytes: bytes, *, barge_in: bool = False) -> int:
        sent = await self._ws.send_audio_utterance(
            pcm_bytes, stream_type=STREAM_MIC_IN, barge_in=barge_in
        )
        self.telemetry.mic_frames_sent += sent
        self.telemetry.last_updated_ts = time.time()
        return sent

    def snapshot(self) -> dict[str, Any]:
        self.telemetry.heartbeat_count = self._ws.heartbeat_count
        self.telemetry.reconnect_count = self._ws.reconnect_count
        if self._ws.last_error:
            self.telemetry.last_error = self._ws.last_error
        return self.telemetry.to_dict()

    async def _on_connection_change(self, state: str) -> None:
        self.telemetry.connection_state = state
        self.telemetry.reconnect_count = self._ws.reconnect_count
        self.telemetry.last_updated_ts = time.time()

    async def _on_audio_frame(self, frame: AudioFrame) -> None:
        self.telemetry.tts_frames_received += 1
        self.telemetry.tts_bytes_received += len(frame.payload)
        self.telemetry.last_updated_ts = time.time()

    async def _on_audio_utterance(self, stream_type: int, audio: bytes) -> None:
        del stream_type
        self.received_tts_utterances.append(audio)
        self.telemetry.tts_utterances_received += 1
        self.telemetry.last_updated_ts = time.time()

    async def _on_event(self, evt: dict[str, Any]) -> None:
        self.telemetry.last_updated_ts = time.time()
        etype = evt.get("type")
        if etype == "state_change":
            state_val = str(evt.get("state") or "IDLE")
            self.telemetry.agent_state = state_val
            state_enum = AgentState.IDLE
            with contextlib.suppress(ValueError):
                state_enum = AgentState(state_val)
            default_expr, default_led = VISUAL_METADATA[state_enum]
            expr = str(evt.get("expression") or default_expr)
            led = str(evt.get("led_pattern") or default_led)
            self.telemetry.oled_expression = expr
            self.telemetry.led_pattern = led
            self.telemetry.led_rgb = _LED_PATTERN_RGB.get(led, (40, 90, 140))
            if state_enum == AgentState.IDLE:
                self.telemetry.pending_action_id = None
                self.telemetry.pending_prompt = None
                self.telemetry.pending_risk = None
        elif etype == "confirmation_request":
            self.telemetry.pending_action_id = str(evt.get("action_id") or "")
            self.telemetry.pending_prompt = str(evt.get("prompt_text") or "")
            self.telemetry.pending_risk = str(evt.get("risk_level") or "destructive")
        elif etype == "confirmation_response":
            if self.telemetry.pending_action_id == str(evt.get("action_id") or ""):
                self.telemetry.pending_action_id = None
                self.telemetry.pending_prompt = None
                self.telemetry.pending_risk = None
        elif etype == "barge_in":
            self._ws.discard_tts_buffer()
        elif etype == "error":
            self.telemetry.last_error = f"{evt.get('code', 'error')}: {evt.get('message', '')}"


class HardwareSimulator(HardwareDeskClient):
    """Software-only ESP32-S3 desk simulator with synthetic PCM voice helper."""

    async def send_synthetic_voice(self, *, duration_ms: int = 200, freq_hz: float = 440.0) -> int:
        pcm = synthesize_pcm_tone(duration_ms=duration_ms, freq_hz=freq_hz)
        return await self.send_pcm_audio(pcm)
