"""Single-use, expiring confirmation grants bound to exact operation arguments."""
from __future__ import annotations
import hashlib, json, secrets, threading, time
from .models import ConfirmationGrant

class ConfirmationError(RuntimeError):
    pass

class ConfirmationEngine:
    def __init__(self, *, ttl_seconds: float = 120.0, clock=time.time) -> None:
        if ttl_seconds <= 0: raise ValueError("ttl_seconds must be positive")
        self.ttl_seconds, self._clock = ttl_seconds, clock
        self._grants: dict[str, ConfirmationGrant] = {}
        self._lock = threading.RLock()

    @staticmethod
    def digest(arguments: dict) -> str:
        raw = json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
        return hashlib.sha256(raw.encode()).hexdigest()

    def issue(self, operation_id: str, arguments: dict) -> ConfirmationGrant:
        grant = ConfirmationGrant(confirmation_id=secrets.token_urlsafe(24), operation_id=operation_id,
            arguments_digest=self.digest(arguments), expires_at=self._clock()+self.ttl_seconds)
        with self._lock: self._grants[grant.confirmation_id] = grant
        return grant.model_copy(deep=True)

    def consume(self, confirmation_id: str, operation_id: str, arguments: dict) -> ConfirmationGrant:
        with self._lock:
            grant = self._grants.get(confirmation_id)
            if grant is None: raise ConfirmationError("Confirmation does not exist or was already consumed")
            if grant.expires_at <= self._clock():
                self._grants.pop(confirmation_id, None); raise ConfirmationError("Confirmation expired")
            if grant.operation_id != operation_id or grant.arguments_digest != self.digest(arguments):
                raise ConfirmationError("Confirmation does not match this operation")
            self._grants.pop(confirmation_id, None)
            return grant.model_copy(update={"consumed": True})

    def invalidate_operation(self, operation_id: str) -> None:
        with self._lock:
            self._grants = {k:v for k,v in self._grants.items() if v.operation_id != operation_id}
