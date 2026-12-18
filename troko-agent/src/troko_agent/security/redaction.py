"""Redaction helpers for audit records, logs, and operation history."""
from __future__ import annotations

import logging
import re
from typing import Any

_SECRET_KEY = re.compile(
    r"(token|secret|password|passwd|api[_-]?key|authorization|cookie|credential|private[_-]?key)",
    re.I,
)
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_PROVIDER_TOKEN = re.compile(r"\b(?:gsk_[A-Za-z0-9_-]{12,}|AIza[0-9A-Za-z_-]{20,}|EAA[0-9A-Za-z]{20,})\b")


def redact_text(value: str) -> str:
    value = _BEARER.sub("Bearer [REDACTED]", value)
    value = _PROVIDER_TOKEN.sub("[REDACTED_KEY]", value)
    value = re.sub(
        r"(?i)(access_token|refresh_token|api_key|client_secret|verify_token)\s*[:=]\s*[^\s&,;\"']+",
        r"\1=[REDACTED]",
        value,
    )
    return value


class RedactingLogFilter(logging.Filter):
    """Logging filter that scrubs credentials and bearer tokens from emitted log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_text(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    redact_text(arg) if isinstance(arg, str) else arg for arg in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: (redact_text(v) if isinstance(v, str) else v)
                    for k, v in record.args.items()
                }
        return True


def redact(value: Any, *, max_depth: int = 12) -> Any:
    if max_depth <= 0:
        return "[TRUNCATED]"
    if isinstance(value, dict):
        return {str(k): ("[REDACTED]" if _SECRET_KEY.search(str(k)) else redact(v, max_depth=max_depth-1)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v, max_depth=max_depth-1) for v in value[:500]]
    if isinstance(value, str):
        return redact_text(value[:20_000])
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return f"[{type(value).__name__}]"

_PERSONAL_KEYS = re.compile(
    r"(path|src|dst|target|title|summary|description|body|text|query|location|attendee|recipient|^to$|email|phone|url|selector|event|media_url|template|value|note|content|prompt)",
    re.I,
)

def redact_arguments(value: Any, sensitivity: Any) -> Any:
    """Apply stronger redaction according to the tool's declared data sensitivity."""
    level = getattr(sensitivity, "value", str(sensitivity)).lower()
    if level in {"confidential", "secret"}:
        keys = sorted(str(key) for key in value) if isinstance(value, dict) else []
        return {"_redacted": True, "argument_keys": keys}
    if level == "personal":
        if isinstance(value, dict):
            return {
                str(key): ("[REDACTED]" if _PERSONAL_KEYS.search(str(key)) else redact_arguments(item, "public"))
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [redact_arguments(item, "personal") for item in value[:500]]
    return redact(value)
