"""Deterministic request-key helper; it does not promise provider exactly-once semantics."""
from __future__ import annotations
import hashlib, json

def make_idempotency_key(server: str, tool: str, arguments: dict, *, scope: str = "") -> str:
    payload=json.dumps([scope,server,tool,arguments],sort_keys=True,separators=(",",":"),ensure_ascii=False,default=str)
    return hashlib.sha256(payload.encode()).hexdigest()
