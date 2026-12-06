"""SQLite operation journal. Running operations are recovered as uncertain, never retried blindly."""
from __future__ import annotations
import json, sqlite3, uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from troko_agent.security.redaction import redact
from troko_agent.security.confirmation import ConfirmationEngine
from .models import OperationRecord, OperationState, TERMINAL_STATES

class OperationJournalError(RuntimeError): pass

_ALLOWED = {
 OperationState.CREATED: {OperationState.AUTHORIZED, OperationState.CANCELLED, OperationState.FAILED},
 OperationState.AUTHORIZED: {OperationState.PENDING_CONFIRMATION, OperationState.READY, OperationState.CANCELLED, OperationState.FAILED},
 OperationState.PENDING_CONFIRMATION: {OperationState.READY, OperationState.CANCELLED, OperationState.FAILED},
 OperationState.READY: {OperationState.RUNNING, OperationState.CANCELLED},
 OperationState.RUNNING: {OperationState.SUCCEEDED, OperationState.FAILED, OperationState.UNCERTAIN},
}

def _now() -> str: return datetime.now(timezone.utc).isoformat(timespec="milliseconds")

class SQLiteOperationJournal:
 def __init__(self, database: Path | str) -> None: self.database = str(database)
 def _connect(self):
  Path(self.database).expanduser().parent.mkdir(parents=True, exist_ok=True, mode=0o700)
  db=sqlite3.connect(self.database, timeout=5, isolation_level=None); db.row_factory=sqlite3.Row
  db.execute("PRAGMA busy_timeout=5000")
  db.execute("PRAGMA foreign_keys=ON")
  db.execute("PRAGMA journal_mode=WAL")
  db.execute("PRAGMA synchronous=FULL")
  db.execute("CREATE TABLE IF NOT EXISTS operation_schema (version INTEGER NOT NULL)")
  if db.execute("SELECT COUNT(*) FROM operation_schema").fetchone()[0] == 0:
   db.execute("INSERT INTO operation_schema(version) VALUES (1)")
  version=db.execute("SELECT version FROM operation_schema LIMIT 1").fetchone()[0]
  if version > 1: db.close(); raise OperationJournalError(f"Operation journal schema {version} is newer than supported 1")
  db.execute("CREATE TABLE IF NOT EXISTS operations (operation_id TEXT PRIMARY KEY, conversation_id TEXT, server TEXT NOT NULL, tool TEXT NOT NULL, arguments_json TEXT NOT NULL, arguments_hash TEXT NOT NULL, state TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, idempotency_key TEXT, confirmation_id TEXT, result_json TEXT, error TEXT)")
  columns={row[1] for row in db.execute("PRAGMA table_info(operations)").fetchall()}
  if "arguments_hash" not in columns:
   db.execute("ALTER TABLE operations ADD COLUMN arguments_hash TEXT")
   for row in db.execute("SELECT operation_id,arguments_json FROM operations WHERE arguments_hash IS NULL").fetchall():
    db.execute("UPDATE operations SET arguments_hash=? WHERE operation_id=?",(ConfirmationEngine.digest(json.loads(row["arguments_json"])),row["operation_id"]))
  db.execute("CREATE INDEX IF NOT EXISTS idx_operations_state_updated ON operations(state, updated_at)")
  Path(self.database).chmod(0o600)
  db.execute("CREATE TABLE IF NOT EXISTS operation_events (id INTEGER PRIMARY KEY AUTOINCREMENT, operation_id TEXT NOT NULL REFERENCES operations(operation_id), state TEXT NOT NULL, occurred_at TEXT NOT NULL, details_json TEXT NOT NULL)")
  db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_operations_idempotency ON operations(idempotency_key) WHERE idempotency_key IS NOT NULL")
  return db
 def create(self, *, server: str, tool: str, arguments: dict[str, Any], stored_arguments: dict[str, Any] | None = None, conversation_id: str | None = None, idempotency_key: str | None = None) -> OperationRecord:
  now=_now(); oid=str(uuid.uuid4())
  persisted_arguments = arguments if stored_arguments is None else stored_arguments
  args=json.dumps(redact(persisted_arguments), ensure_ascii=False, sort_keys=True, default=str)
  arguments_hash=ConfirmationEngine.digest(arguments)
  try:
   with closing(self._connect()) as db:
    db.execute("BEGIN IMMEDIATE")
    db.execute("INSERT INTO operations(operation_id,conversation_id,server,tool,arguments_json,arguments_hash,state,created_at,updated_at,idempotency_key,confirmation_id,result_json,error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",(oid,conversation_id,server,tool,args,arguments_hash,OperationState.CREATED.value,now,now,idempotency_key,None,None,None))
    db.execute("INSERT INTO operation_events(operation_id,state,occurred_at,details_json) VALUES(?,?,?,?)",(oid,OperationState.CREATED.value,now,"{}"))
    db.commit()
  except sqlite3.IntegrityError as exc: raise OperationJournalError("Idempotency key already belongs to another operation") from exc
  return self.get(oid)
 def get(self, operation_id: str) -> OperationRecord:
  with closing(self._connect()) as db: row=db.execute("SELECT * FROM operations WHERE operation_id=?",(operation_id,)).fetchone()
  if row is None: raise OperationJournalError("Operation not found")
  return self._record(row)
 def transition(self, operation_id: str, state: OperationState, *, confirmation_id: str | None = None, result: Any = None, error: str | None = None, details: Any = None) -> OperationRecord:
  now=_now()
  with closing(self._connect()) as db:
   db.execute("BEGIN IMMEDIATE")
   row=db.execute("SELECT * FROM operations WHERE operation_id=?",(operation_id,)).fetchone()
   if row is None: db.rollback(); raise OperationJournalError("Operation not found")
   current=OperationState(row["state"])
   if state not in _ALLOWED.get(current,set()): db.rollback(); raise OperationJournalError(f"Invalid operation transition: {current.value} -> {state.value}")
   result_json=json.dumps(redact(result),ensure_ascii=False,default=str) if result is not None else row["result_json"]
   err=str(error)[:2000] if error else None
   db.execute("UPDATE operations SET state=?,updated_at=?,confirmation_id=COALESCE(?,confirmation_id),result_json=?,error=? WHERE operation_id=?",(state.value,now,confirmation_id,result_json,err,operation_id))
   db.execute("INSERT INTO operation_events(operation_id,state,occurred_at,details_json) VALUES(?,?,?,?)",(operation_id,state.value,now,json.dumps(redact(details or {}),ensure_ascii=False,default=str)))
   db.commit()
  return self.get(operation_id)
 def set_confirmation_id(self, operation_id: str, confirmation_id: str) -> OperationRecord:
  with closing(self._connect()) as db:
   db.execute("BEGIN IMMEDIATE")
   now=_now()
   cursor=db.execute("UPDATE operations SET confirmation_id=?,updated_at=? WHERE operation_id=? AND state=?",(confirmation_id,now,operation_id,OperationState.PENDING_CONFIRMATION.value))
   if cursor.rowcount == 0: db.rollback(); raise OperationJournalError("Operation is not awaiting confirmation")
   db.execute("INSERT INTO operation_events(operation_id,state,occurred_at,details_json) VALUES(?,?,?,?)",(operation_id,OperationState.PENDING_CONFIRMATION.value,now,json.dumps({"confirmation_id":confirmation_id})))
   db.commit()
  return self.get(operation_id)
 def recover_after_restart(self) -> list[OperationRecord]:
  """Mark interrupted RUNNING operations uncertain; approvals never survive restart."""
  with closing(self._connect()) as db:
   db.execute("BEGIN IMMEDIATE")
   rows=db.execute("SELECT operation_id,state FROM operations WHERE state IN (?,?,?,?,?)",(OperationState.CREATED.value,OperationState.AUTHORIZED.value,OperationState.READY.value,OperationState.RUNNING.value,OperationState.PENDING_CONFIRMATION.value)).fetchall()
   now=_now(); recovered=[]
   for row in rows:
    target=OperationState.UNCERTAIN if row["state"]==OperationState.RUNNING.value else OperationState.CANCELLED
    db.execute("UPDATE operations SET state=?,updated_at=?,error=? WHERE operation_id=?",(target.value,now,"Interrupted by process restart; manual reconciliation required" if target==OperationState.UNCERTAIN else "Confirmation invalidated by process restart",row["operation_id"]))
    db.execute("INSERT INTO operation_events(operation_id,state,occurred_at,details_json) VALUES(?,?,?,?)",(row["operation_id"],target.value,now,'{"recovered":true}'))
    recovered.append(row["operation_id"])
   db.commit()
  return [self.get(oid) for oid in recovered]
 @staticmethod
 def _record(row: sqlite3.Row) -> OperationRecord:
  return OperationRecord(operation_id=row["operation_id"],conversation_id=row["conversation_id"],server=row["server"],tool=row["tool"],arguments=json.loads(row["arguments_json"]),arguments_hash=row["arguments_hash"],state=row["state"],created_at=row["created_at"],updated_at=row["updated_at"],idempotency_key=row["idempotency_key"],confirmation_id=row["confirmation_id"],result=json.loads(row["result_json"]) if row["result_json"] else None,error=row["error"])
