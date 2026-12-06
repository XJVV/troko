"""Environment-backed secret access; secret values are never serialized to model context."""
from __future__ import annotations
import os

class SecretError(RuntimeError): pass

class EnvironmentSecretStore:
    def __init__(self, prefix: str = "TROKO_SECRET_") -> None: self.prefix = prefix
    def get(self, name: str) -> str:
        if not name or not name.replace("_", "").isalnum(): raise SecretError("Invalid secret name")
        value = os.environ.get(self.prefix + name)
        if not value: raise SecretError(f"Secret {name!r} is not configured")
        return value
