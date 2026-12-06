"""Security and execution metadata shared by the Troko control plane."""
from __future__ import annotations
from enum import StrEnum
from pydantic import BaseModel, ConfigDict, Field

class OperationType(StrEnum):
    READ = "read"
    WRITE = "write"
    DELETE = "delete"
    COMMUNICATE = "communicate"
    EXECUTE = "execute"

class RiskLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"

class Sensitivity(StrEnum):
    PUBLIC = "public"
    PERSONAL = "personal"
    CONFIDENTIAL = "confidential"
    SECRET = "secret"

class Idempotency(StrEnum):
    SAFE = "safe"
    PROVIDER_SUPPORTED = "provider_supported"
    UNSAFE = "unsafe"

class ToolSecurityMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    capabilities: frozenset[str] = frozenset()
    operation_type: OperationType = OperationType.READ
    risk_level: RiskLevel = RiskLevel.LOW
    sensitivity: Sensitivity = Sensitivity.PERSONAL
    permissions: frozenset[str] = frozenset()
    requires_confirmation: bool = False
    cleanup_only: bool = False
    idempotency: Idempotency = Idempotency.SAFE
    timeout_seconds: float = Field(default=30.0, gt=0, le=600)

class AuthorizationDecision(BaseModel):
    allowed: bool
    reason: str
    matched_policy: str | None = None

class ConfirmationGrant(BaseModel):
    confirmation_id: str
    operation_id: str
    arguments_digest: str
    expires_at: float
    consumed: bool = False
