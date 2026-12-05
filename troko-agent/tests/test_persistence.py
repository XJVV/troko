"""Tests for durable local agent conversation persistence."""

from __future__ import annotations

import sqlite3
import stat

import pytest
from troko_agent.llm.canonical_history import (
    CanonicalHistory,
    CanonicalMessage,
    ToolCallPart,
)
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



def test_restart_marks_tool_calls_without_recorded_results_as_uncertain() -> None:
    history = CanonicalHistory()
    history.add_user("Mueve el archivo")
    history.add_assistant_tool_calls(
        [ToolCallPart(id="tool-1", name="move_file", arguments={"src": "/tmp/a"})]
    )

    history.recover_after_restart()

    recovered = history.messages[-1]
    assert recovered.role == "tool"
    assert recovered.tool_result is not None
    assert recovered.tool_result.is_error is True
    assert recovered.tool_result.content.startswith("[INTERRUPTED]")


def test_restart_invalidates_an_unanswered_confirmation_prompt() -> None:
    history = CanonicalHistory()
    history.add_user("Mueve el archivo")
    history.add_assistant_tool_calls(
        [ToolCallPart(id="tool-2", name="move_file", arguments={"src": "/tmp/a"})]
    )
    history.add_tool_result(
        "tool-2",
        "move_file",
        "[CONFIRMACIÓN REQUERIDA] move_file(...) NO se ha ejecutado todavía.",
    )
    history.add_assistant_text("¿Lo confirmas?")

    history.recover_after_restart()

    assert "ya no está activa" in (history.messages[-1].content or "")



def test_database_is_exclusive_to_one_running_agent_process(tmp_path) -> None:
    database = tmp_path / "agent.sqlite3"
    first = SQLiteAgentStore(database)
    second = SQLiteAgentStore(database)
    first.open()

    with pytest.raises(PersistenceError, match="already using"):
        second.open()

    first.close()
    second.open()
    second.close()
