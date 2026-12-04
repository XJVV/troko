"""Core orchestration primitives: typed EventBus and deterministic state machine."""

from troko_agent.core.events import (
    VISUAL_METADATA,
    AgentState,
    AssistantTextEvent,
    BargeInEvent,
    ConfirmationRequestEvent,
    ConfirmationResponseEvent,
    EventBus,
    StateChangeEvent,
    ToolEvent,
    TranscriptEvent,
    TrokoEvent,
)
from troko_agent.core.state_machine import (
    AgentStateMachine,
    ConfirmationDecision,
    PendingAction,
    PendingToolCall,
    classify_confirmation,
)

__all__ = [
    "AgentState",
    "AgentStateMachine",
    "AssistantTextEvent",
    "BargeInEvent",
    "ConfirmationDecision",
    "ConfirmationRequestEvent",
    "ConfirmationResponseEvent",
    "EventBus",
    "PendingAction",
    "PendingToolCall",
    "StateChangeEvent",
    "ToolEvent",
    "TranscriptEvent",
    "TrokoEvent",
    "VISUAL_METADATA",
    "classify_confirmation",
]
