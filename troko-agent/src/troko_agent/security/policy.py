"""Local authoritative, deny-by-default policy evaluation."""
from __future__ import annotations
import json
from pathlib import Path
from typing import Any
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from .models import AuthorizationDecision, OperationType, RiskLevel, Sensitivity, ToolSecurityMetadata

class PolicyRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=100)
    server: str = "*"
    tool: str = "*"
    allow: bool = False
    permissions: frozenset[str] = frozenset()
    max_risk: RiskLevel = RiskLevel.LOW
    max_sensitivity: Sensitivity = Sensitivity.PERSONAL
    operation_types: frozenset[OperationType] = frozenset(OperationType)

class PolicyDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = 1
    default: str = "deny"
    rules: list[PolicyRule] = Field(default_factory=list)

    @classmethod
    def load(cls, path: Path | str) -> "PolicyDocument":
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
            doc = cls.model_validate(raw)
        except (OSError, json.JSONDecodeError, ValidationError) as exc:
            raise ValueError(f"Invalid security policy {path}: {exc}") from exc
        if doc.version != 1 or doc.default != "deny":
            raise ValueError("Only security policy version 1 with default=deny is supported")
        return doc

class PolicyEngine:
    def __init__(self, document: PolicyDocument | None = None) -> None:
        self._document = document or PolicyDocument()

    def authorize(self, server: str, tool: str, metadata: ToolSecurityMetadata, *, granted_permissions: set[str] | frozenset[str] = frozenset()) -> AuthorizationDecision:
        for rule in self._document.rules:
            if rule.server not in ("*", server) or rule.tool not in ("*", tool):
                continue
            if not rule.allow:
                return AuthorizationDecision(allowed=False, reason="Denied by local policy", matched_policy=rule.id)
            if metadata.risk_level not in _RISK_ORDER[:_RISK_ORDER.index(rule.max_risk)+1]:
                return AuthorizationDecision(allowed=False, reason="Risk exceeds policy limit", matched_policy=rule.id)
            if metadata.sensitivity not in _SENS_ORDER[:_SENS_ORDER.index(rule.max_sensitivity)+1]:
                return AuthorizationDecision(allowed=False, reason="Sensitivity exceeds policy limit", matched_policy=rule.id)
            if metadata.operation_type not in rule.operation_types:
                return AuthorizationDecision(allowed=False, reason="Operation type not permitted", matched_policy=rule.id)
            required = set(metadata.permissions) | set(rule.permissions)
            if not required.issubset(granted_permissions):
                return AuthorizationDecision(allowed=False, reason="Required permission is not granted", matched_policy=rule.id)
            return AuthorizationDecision(allowed=True, reason="Allowed by local policy", matched_policy=rule.id)
        return AuthorizationDecision(allowed=False, reason="No matching allow rule (default deny)")

_RISK_ORDER = [RiskLevel.LOW, RiskLevel.MEDIUM, RiskLevel.HIGH, RiskLevel.CRITICAL]
_SENS_ORDER = [Sensitivity.PUBLIC, Sensitivity.PERSONAL, Sensitivity.CONFIDENTIAL, Sensitivity.SECRET]
