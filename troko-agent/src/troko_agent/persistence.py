"""Durable local SQLite journal for Troko's canonical conversation history."""

from __future__ import annotations

import fcntl
import logging
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

if TYPE_CHECKING:
    from troko_agent.llm.canonical_history import CanonicalMessage

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
DEFAULT_HISTORY_RETENTION = 500
MAX_MESSAGE_BYTES = 256_000
MAX_HISTORY_BYTES = 16_000_000


class PersistenceError(RuntimeError):
    """Raised when durable agent state cannot be safely read or written."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class SQLiteAgentStore:
    """SQLite-backed journal. Only canonical messages are persisted; runtime approvals are not."""

    def __init__(
        self,
        path: Path | str,
        *,
        max_messages: int = DEFAULT_HISTORY_RETENTION,
    ) -> None:
        if max_messages < 1:
            raise ValueError("max_messages must be positive")
        self.path = Path(path).expanduser()
        self.max_messages = max_messages
        self._connection: sqlite3.Connection | None = None
        self._conversation_id: str | None = None
        self._lock_file: TextIO | None = None
        self._lock = threading.RLock()

    @property
    def is_open(self) -> bool:
        return self._connection is not None

    @property
    def conversation_id(self) -> str | None:
        return self._conversation_id

    def open(self) -> None:
        """Open the database, apply forward-only schema migration, and resume latest history."""
        with self._lock:
            if self._connection is not None:
                return
            parent_existed = self.path.parent.exists()
            connection: sqlite3.Connection | None = None
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                if not parent_existed:
                    self.path.parent.chmod(0o700)
                lock_path = self.path.with_name(self.path.name + ".lock")
                lock_file = lock_path.open("a+", encoding="utf-8")
                os.chmod(lock_path, 0o600)
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    lock_file.close()
                    raise PersistenceError(
                        "Another Troko process is already using this agent database."
                    ) from exc
                self._lock_file = lock_file
                connection = sqlite3.connect(
                    self.path,
                    timeout=5.0,
                    isolation_level=None,
                    check_same_thread=False,
                )
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA foreign_keys = ON")
                connection.execute("PRAGMA busy_timeout = 5000")
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("PRAGMA synchronous = FULL")

                version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                if version > SCHEMA_VERSION:
                    raise PersistenceError(
                        f"Database schema {version} is newer than supported {SCHEMA_VERSION}."
                    )
                if version < 1:
                    connection.executescript(
                        """
                        BEGIN IMMEDIATE;
                        CREATE TABLE conversations (
                            id TEXT PRIMARY KEY,
                            created_at TEXT NOT NULL,
                            updated_at TEXT NOT NULL
                        );
                        CREATE TABLE messages (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            conversation_id TEXT NOT NULL
                                REFERENCES conversations(id) ON DELETE CASCADE,
                            position INTEGER NOT NULL,
                            payload_json TEXT NOT NULL,
                            created_at TEXT NOT NULL,
                            UNIQUE(conversation_id, position)
                        );
                        CREATE INDEX idx_messages_conversation_position
                            ON messages(conversation_id, position);
                        PRAGMA user_version = 1;
                        COMMIT;
                        """
                    )
                self._connection = connection
                self.path.chmod(0o600)
                row = connection.execute(
                    "SELECT id FROM conversations ORDER BY updated_at DESC LIMIT 1"
                ).fetchone()
                now = _utc_now()
                if row is None:
                    self._conversation_id = str(uuid.uuid4())
                    connection.execute(
                        "INSERT INTO conversations(id, created_at, updated_at) VALUES (?, ?, ?)",
                        (self._conversation_id, now, now),
                    )
                else:
                    self._conversation_id = str(row["id"])
                    connection.execute(
                        "UPDATE conversations SET updated_at = ? WHERE id = ?",
                        (now, self._conversation_id),
                    )
            except Exception as exc:
                if self._connection is not None:
                    self._connection.close()
                    self._connection = None
                elif connection is not None:
                    connection.close()
                if self._lock_file is not None:
                    fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
                    self._lock_file.close()
                    self._lock_file = None
                if isinstance(exc, PersistenceError):
                    raise
                raise PersistenceError(f"Could not open agent database at {self.path}: {exc}") from exc

    def load_history(self) -> list[CanonicalMessage]:
        """Load canonical messages in order; malformed persisted data fails closed."""
        from troko_agent.llm.canonical_history import CanonicalMessage

        with self._lock:
            connection = self._require_connection()
            rows = connection.execute(
                "SELECT payload_json FROM messages "
                "WHERE conversation_id = ? ORDER BY position",
                (self._require_conversation(),),
            ).fetchall()
            try:
                return [CanonicalMessage.model_validate_json(row["payload_json"]) for row in rows]
            except Exception as exc:
                raise PersistenceError(f"Stored conversation history is invalid: {exc}") from exc

    def replace_history(self, messages: list[CanonicalMessage]) -> None:
        """Atomically replace the active history snapshot and enforce retention."""
        with self._lock:
            connection = self._require_connection()
            conversation_id = self._require_conversation()
            payloads: list[str] = []
            for message in messages[-self.max_messages :]:
                payload = message.model_dump_json(exclude={"google_raw_content"})
                payload_size = len(payload.encode("utf-8"))
                if payload_size > MAX_MESSAGE_BYTES:
                    raise PersistenceError("A conversation message exceeds the persistence size limit.")
                payloads.append(payload)

            if sum(len(payload.encode("utf-8")) for payload in payloads) > MAX_HISTORY_BYTES:
                raise PersistenceError("Conversation history exceeds the total persistence size limit.")
            retained = payloads
            now = _utc_now()
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "DELETE FROM messages WHERE conversation_id = ?", (conversation_id,)
                )
                connection.executemany(
                    "INSERT INTO messages(conversation_id, position, payload_json, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    [
                        (conversation_id, index, payload, now)
                        for index, payload in enumerate(retained)
                    ],
                )
                connection.execute(
                    "UPDATE conversations SET updated_at = ? WHERE id = ?",
                    (now, conversation_id),
                )
                connection.execute("COMMIT")
            except Exception as exc:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise PersistenceError(f"Could not persist conversation history: {exc}") from exc

    def close(self) -> None:
        """Checkpoint the WAL and close the database connection."""
        with self._lock:
            connection, self._connection = self._connection, None
            self._conversation_id = None
            if connection is None:
                return
            try:
                connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                logger.warning("Could not checkpoint agent database WAL", exc_info=True)
            finally:
                connection.close()
                if self._lock_file is not None:
                    fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
                    self._lock_file.close()
                    self._lock_file = None

    def _require_connection(self) -> sqlite3.Connection:
        if self._connection is None:
            raise PersistenceError("Agent database is not open.")
        return self._connection

    def _require_conversation(self) -> str:
        if self._conversation_id is None:
            raise PersistenceError("No active conversation is available.")
        return self._conversation_id
