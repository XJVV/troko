"""Binary PCM & JSON WebSocket protocol for Troko Desk (GUI + ESP32-S3)."""

from __future__ import annotations

import json
import struct
from dataclasses import dataclass
from typing import Any, Literal, Union

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from troko_agent.core.events import BaseEvent, now_ms

# Binary audio format: 16 kHz, 16-bit signed LE, mono, 32 ms frames (512 samples = 1024 bytes).
AUDIO_SAMPLE_RATE = 16_000
AUDIO_CHANNELS = 1
AUDIO_SAMPLE_WIDTH = 2
AUDIO_FRAME_SAMPLES = 512
AUDIO_FRAME_BYTES = AUDIO_FRAME_SAMPLES * AUDIO_SAMPLE_WIDTH  # 1024 bytes

HEADER_FORMAT = "<BBH"
HEADER_SIZE = struct.calcsize(HEADER_FORMAT)  # 4 bytes

STREAM_MIC_IN = 0x01
STREAM_TTS_OUT = 0x02

FLAG_BOS = 0x01
FLAG_EOS = 0x02
FLAG_BARGE_IN = 0x04

ClientRole = Literal["cli", "gui", "hardware"]

# Hardware (ESP32-S3) receives only compact state, barge-in, confirmation, and heartbeat events.
HARDWARE_ALLOWED_EVENTS: frozenset[str] = frozenset(
    {
        "state_change",
        "barge_in",
        "confirmation_request",
        "confirmation_response",
        "error",
        "ping",
        "pong",
    }
)
GUI_ALLOWED_EVENTS: frozenset[str] = frozenset(
    {
        "state_change",
        "transcript",
        "assistant_text",
        "tool_event",
        "confirmation_request",
        "confirmation_response",
        "barge_in",
        "error",
        "history_snapshot",
        "ping",
        "pong",
    }
)


class ProtocolError(ValueError):
    """Malformed binary or JSON WebSocket frame."""


@dataclass(frozen=True)
class AudioFrame:
    """Decoded binary audio frame."""

    stream_type: int
    flags: int
    seq_num: int
    payload: bytes

    @property
    def is_bos(self) -> bool:
        return bool(self.flags & FLAG_BOS)

    @property
    def is_eos(self) -> bool:
        return bool(self.flags & FLAG_EOS)

    @property
    def is_barge_in(self) -> bool:
        return bool(self.flags & FLAG_BARGE_IN)


def pack_audio_frame(
    stream_type: int,
    flags: int,
    seq_num: int,
    pcm_payload: bytes,
) -> bytes:
    """Pack a binary PCM frame with the 4-byte ``<BBH`` header."""
    if stream_type not in (STREAM_MIC_IN, STREAM_TTS_OUT):
        raise ProtocolError(f"Unsupported stream_type: {stream_type:#x}")
    if not (0 <= flags <= 0xFF):
        raise ProtocolError(f"Invalid flags byte: {flags}")
    header = struct.pack(HEADER_FORMAT, stream_type, flags, seq_num & 0xFFFF)
    return header + pcm_payload


def unpack_audio_frame(data: bytes) -> AudioFrame:
    """Unpack a binary WebSocket frame into ``AudioFrame``."""
    if len(data) < HEADER_SIZE:
        raise ProtocolError(f"Binary frame too short: {len(data)} bytes (min {HEADER_SIZE})")
    stream_type, flags, seq_num = struct.unpack(HEADER_FORMAT, data[:HEADER_SIZE])
    if stream_type not in (STREAM_MIC_IN, STREAM_TTS_OUT):
        raise ProtocolError(f"Unsupported stream_type: {stream_type:#x}")
    return AudioFrame(
        stream_type=stream_type,
        flags=flags,
        seq_num=seq_num,
        payload=data[HEADER_SIZE:],
    )


def chunk_pcm_frames(
    pcm_bytes: bytes,
    stream_type: int = STREAM_TTS_OUT,
    start_seq: int = 0,
    *,
    bos: bool = True,
    eos: bool = True,
    barge_in: bool = False,
) -> list[bytes]:
    """Slice 16 kHz int16 mono PCM into 1024-byte (32 ms) framed packets."""
    if not pcm_bytes:
        flags = (FLAG_BOS if bos else 0) | (FLAG_EOS if eos else 0) | (
            FLAG_BARGE_IN if barge_in else 0
        )
        return [pack_audio_frame(stream_type, flags, start_seq, b"")]

    chunks = [
        pcm_bytes[i : i + AUDIO_FRAME_BYTES]
        for i in range(0, len(pcm_bytes), AUDIO_FRAME_BYTES)
    ]
    frames: list[bytes] = []
    last_idx = len(chunks) - 1
    for idx, chunk in enumerate(chunks):
        flags = 0
        if bos and idx == 0:
            flags |= FLAG_BOS
        if eos and idx == last_idx:
            flags |= FLAG_EOS
        if barge_in and idx == 0:
            flags |= FLAG_BARGE_IN
        frames.append(pack_audio_frame(stream_type, flags, (start_seq + idx) & 0xFFFF, chunk))
    return frames


class HelloMessage(BaseModel):
    type: Literal["hello"] = "hello"
    role: Literal["gui", "hardware"]
    token: str = Field(min_length=32, max_length=256)
    device_id: str = Field(min_length=1)
    capabilities: list[str] = Field(default_factory=list)


class PingMessage(BaseModel):
    type: Literal["ping"] = "ping"
    ts_ms: int = Field(default_factory=now_ms)


class PongMessage(BaseModel):
    type: Literal["pong"] = "pong"
    ts_ms: int = Field(default_factory=now_ms)


class ConfirmationResponseMessage(BaseModel):
    type: Literal["confirmation_response"] = "confirmation_response"
    action_id: str = Field(min_length=1, max_length=64)
    decision: Literal["approve", "reject"]
    source: Literal["voice", "gui", "hardware_button"] = "gui"


class BargeInMessage(BaseModel):
    type: Literal["barge_in"] = "barge_in"
    reason: Literal["voice_detected", "button_press"] = "button_press"


class UserTextMessage(BaseModel):
    type: Literal["user_text"] = "user_text"
    text: str = Field(min_length=1)


class GetHistoryMessage(BaseModel):
    type: Literal["get_history"] = "get_history"
    limit: int = Field(default=50, ge=1, le=200)


InboundClientMessage = Union[
    HelloMessage,
    PingMessage,
    PongMessage,
    ConfirmationResponseMessage,
    BargeInMessage,
    UserTextMessage,
    GetHistoryMessage,
]

_INBOUND_ADAPTER: TypeAdapter[InboundClientMessage] = TypeAdapter(InboundClientMessage)


def parse_client_message(raw: str) -> InboundClientMessage:
    """Parse and validate an inbound JSON text message from any client."""
    try:
        data: Any = json.loads(raw)
        return _INBOUND_ADAPTER.validate_python(data)
    except (ValueError, ValidationError) as exc:
        raise ProtocolError(f"Invalid client JSON message: {exc}") from exc


def should_deliver_to_role(role: ClientRole, event_type: str) -> bool:
    """Return True if *event_type* should be sent to a client with *role*."""
    if role == "hardware":
        return event_type in HARDWARE_ALLOWED_EVENTS
    return event_type in GUI_ALLOWED_EVENTS


def event_to_json(event: BaseEvent | BaseModel) -> str:
    """Serialize any protocol/EventBus model to compact JSON text."""
    if isinstance(event, BaseEvent):
        payload = event.to_wire_dict()
    else:
        payload = event.model_dump(mode="json")
    return json.dumps(payload, ensure_ascii=False)
