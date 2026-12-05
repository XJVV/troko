"""Tests for durable local agent conversation persistence."""

from __future__ import annotations

import sqlite3
import stat

import pytest
from troko_agent.llm.canonical_history import CanonicalHistory, CanonicalMessage
from troko_agent.persistence import PersistenceError, SQLiteAgentStore


def test_canonical_history_survives_store_reopen(tmp_path) -> None:
    database = tmp_path / "state" / "agent.sqlite3"
    store = SQLiteAgentStore(database)
    store.open()
    history = CanonicalHistory(on_change=store.replace_history)

    history.add_user("Hola Troko")
    history.add_assistant_text("Hola, ¿qué necesitas?", provider_model="google:test")
    conversation_id = store.conversation_id
    store.close()

    restored_store = SQLiteAgentStore(database)
    restored_store.open()
    restored = restored_store.load_history()

    assert restored_store.conversation_id == conversation_id
    assert [message.role for message in restored] == ["user", "assistant"]
    assert restored[0].content == "Hola Troko"
    assert restored[1].content == "Hola, ¿qué necesitas?"
    restored_store.close()


def test_persisted_history_is_bounded_by_retention_limit(tmp_path) -> None:
    store = SQLiteAgentStore(tmp_path / "agent.sqlite3", max_messages=2)
    store.open()
    history = CanonicalHistory(on_change=store.replace_history)

    history.add_user("uno")
    history.add_assistant_text("dos")
    history.add_user("tres")

    restored = store.load_history()
    assert [message.content for message in restored] == ["dos", "tres"]
    store.close()


def test_provider_specific_raw_payload_is_not_persisted(tmp_path) -> None:
    database = tmp_path / "agent.sqlite3"
    store = SQLiteAgentStore(database)
    store.open()
    message = CanonicalMessage(
        role="assistant",
        content="Respuesta",
        provider_model="google:test",
        google_raw_content={"thought_signature": "must-not-be-stored"},
    )

    store.replace_history([message])
    store.close()

    with sqlite3.connect(database) as connection:
        payload = connection.execute("SELECT payload_json FROM messages").fetchone()[0]
    assert "thought_signature" not in payload
    assert "must-not-be-stored" not in payload


def test_database_and_new_state_directory_are_private(tmp_path) -> None:
    state_dir = tmp_path / "private-state"
    database = state_dir / "agent.sqlite3"
    store = SQLiteAgentStore(database)
    store.open()

    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(database.stat().st_mode) == 0o600
    store.close()


def test_newer_schema_version_fails_closed(tmp_path) -> None:
    database = tmp_path / "agent.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA user_version = 99")

    store = SQLiteAgentStore(database)
    with pytest.raises(PersistenceError, match="newer than supported"):
        store.open()
