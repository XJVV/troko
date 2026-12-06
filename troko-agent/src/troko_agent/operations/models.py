"""Durable operation lifecycle models."""
from __future__ import annotations
from enum import StrEnum
from typing import Any
from pydantic import BaseModel, ConfigDict, Field

class OperationState(StrEnum):
    CREATED = "created"
    AUTHORIZED = "authorized"
    PENDING_CONFIRMATION = "pending_confirmation"
    READY = "ready"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNCERTAIN = "uncertain"
    CANCELLED = "cancelled"

TERMINAL_STATES = {OperationState.SUCCEEDED, OperationState.FAILED, OperationState.UNCERTAIN, OperationState.CANCELLED}

class OperationRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str
    conversation_id: str | None = None
    server: str
    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    arguments_hash: str
    state: OperationState = OperationState.CREATED
    created_at: str
    updated_at: str
    idempotency_key: str | None = None
    confirmation_id: str | None = None
    result: Any = None
    error: str | None = None
