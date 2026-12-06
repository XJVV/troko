"""Durable SQLite audit trail with mandatory argument/result redaction."""
from __future__ import annotations
import json, sqlite3, uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from .redaction import redact

class AuditEngine:
    def __init__(self, database: Path | str) -> None: self.database = str(database)
    def record(self, event: str, *, operation_id: str | None = None, actor: str = "agent", details: Any = None) -> str:
        Path(self.database).expanduser().parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        event_id = str(uuid.uuid4()); now = datetime.now(timezone.utc).isoformat()
        payload = json.dumps(redact(details or {}), ensure_ascii=False, sort_keys=True, default=str)
        with sqlite3.connect(self.database, timeout=5) as db:
            db.execute("CREATE TABLE IF NOT EXISTS audit_events (id TEXT PRIMARY KEY, occurred_at TEXT NOT NULL, event TEXT NOT NULL, operation_id TEXT, actor TEXT NOT NULL, details_json TEXT NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_audit_operation_time ON audit_events(operation_id, occurred_at)")
            db.execute("INSERT INTO audit_events VALUES (?, ?, ?, ?, ?, ?)", (event_id, now, event, operation_id, actor, payload))
        Path(self.database).chmod(0o600)
        return event_id
