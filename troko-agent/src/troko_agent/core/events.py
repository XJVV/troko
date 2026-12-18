"""Typed async EventBus decoupling agent core, audio, CLI, GUI, and hardware."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Any, Literal, Union

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class AgentState(StrEnum):
    """Deterministic runtime states of Troko."""

    IDLE = "IDLE"
    LISTENING = "LISTENING"
    TRANSCRIBING = "TRANSCRIBING"
    THINKING = "THINKING"
    EXECUTING_TOOLS = "EXECUTING_TOOLS"
    AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
    SPEAKING = "SPEAKING"
    ERROR = "ERROR"


# Visual mapping for ESP32-S3 OLED 128x64 expressions & WS2812B 16-LED ring patterns.
VISUAL_METADATA: dict[AgentState, tuple[str, str]] = {
    AgentState.IDLE: ("neutral", "breathing_soft"),
    AgentState.LISTENING: ("listening", "pulse_cyan"),
    AgentState.TRANSCRIBING: ("focused", "spin_blue"),
    AgentState.THINKING: ("thinking", "chase_amber"),
    AgentState.EXECUTING_TOOLS: ("working", "pulse_purple"),
    AgentState.AWAITING_CONFIRMATION: ("curious", "blink_yellow"),
    AgentState.SPEAKING: ("happy", "wave_green"),
    AgentState.ERROR: ("sad", "flash_red"),
}


def now_ms() -> int:
    return int(time.time() * 1000)


class BaseEvent(BaseModel):
    """Base model for all EventBus events."""

    ts_ms: int = Field(default_factory=now_ms)

    def to_wire_dict(self) -> dict[str, Any]:
        """Serialize as wire JSON dict matching the WebSocket contract."""
        return self.model_dump(mode="json", exclude={"ts_ms"})


class StateChangeEvent(BaseEvent):
    type: Literal["state_change"] = "state_change"
    state: AgentState
    previous_state: AgentState | None = None
    expression: str
    led_pattern: str
    detail: str | None = None

    @classmethod
    def from_state(
        cls,
        state: AgentState,
        previous_state: AgentState | None = None,
        detail: str | None = None,
    ) -> StateChangeEvent:
        expression, led_pattern = VISUAL_METADATA[state]
        return cls(
            state=state,
            previous_state=previous_state,
            expression=expression,
            led_pattern=led_pattern,
            detail=detail,
        )


class TranscriptEvent(BaseEvent):
    type: Literal["transcript"] = "transcript"
    text: str
    is_final: bool = True


class AssistantTextEvent(BaseEvent):
    type: Literal["assistant_text"] = "assistant_text"
    text: str
    model_used: str = ""
    latency_ms: int = 0


class ToolEvent(BaseEvent):
    type: Literal["tool_event"] = "tool_event"
    tool: str
    server: str
    status: Literal["running", "ok", "error"]
    summary: str = ""


class ConfirmationRequestEvent(BaseEvent):
    type: Literal["confirmation_request"] = "confirmation_request"
    action_id: str
    prompt_text: str
    risk_level: Literal["low", "medium", "high"] = "medium"
    targets: list[str] = Field(default_factory=list)


class ConfirmationResponseEvent(BaseEvent):
    type: Literal["confirmation_response"] = "confirmation_response"
    action_id: str
    decision: Literal["approve", "reject"]
    source: Literal["voice", "gui", "hardware_button"]


class BargeInEvent(BaseEvent):
    type: Literal["barge_in"] = "barge_in"
    reason: Literal["voice_detected", "button_press"]


class ErrorEvent(BaseEvent):
    type: Literal["error"] = "error"
    code: str
    message: str
    recoverable: bool = True


class HistorySnapshotEvent(BaseEvent):
    type: Literal["history_snapshot"] = "history_snapshot"
    messages: list[dict[str, str]] = []


TrokoEvent = Union[
    StateChangeEvent,
    TranscriptEvent,
    AssistantTextEvent,
    ToolEvent,
    ConfirmationRequestEvent,
    ConfirmationResponseEvent,
    BargeInEvent,
    ErrorEvent,
    HistorySnapshotEvent,
]

EventHandler = Callable[[Any], Union[None, Awaitable[None]]]


class EventBus:
    """In-process typed pub/sub event bus with error-isolated listeners."""

    def __init__(self) -> None:
        self._typed: dict[str, list[EventHandler]] = defaultdict(list)
        self._global: list[EventHandler] = []

    def subscribe(self, event_type: str, handler: EventHandler) -> Callable[[], None]:
        """Subscribe *handler* to events matching ``event.type == event_type``."""
        self._typed[event_type].append(handler)

        def _unsubscribe() -> None:
            handlers = self._typed.get(event_type)
            if handlers and handler in handlers:
                handlers.remove(handler)

        return _unsubscribe

    def subscribe_all(self, handler: EventHandler) -> Callable[[], None]:
        """Subscribe *handler* to every published event."""
        self._global.append(handler)

        def _unsubscribe() -> None:
            if handler in self._global:
                self._global.remove(handler)

        return _unsubscribe

    async def publish(self, event: TrokoEvent) -> None:
        """Deliver *event* to matching subscribers without letting one failure break others."""
        handlers = [*self._typed.get(event.type, ()), *self._global]
        for handler in handlers:
            try:
                outcome = handler(event)
                if inspect.isawaitable(outcome):
                    await outcome
            except Exception:  # noqa: BLE001
                logger.exception("EventBus subscriber failed on %s", event.type)

    def publish_background(self, event: TrokoEvent) -> None:
        """Schedule *event* publication when inside a running loop (sync convenience)."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self.publish(event))
