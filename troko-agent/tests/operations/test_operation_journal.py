from __future__ import annotations
import pytest
from troko_agent.operations import OperationState, SQLiteOperationJournal
from troko_agent.operations.journal import OperationJournalError

def test_operation_lifecycle_and_redacted_arguments(tmp_path):
    journal=SQLiteOperationJournal(tmp_path/"agent.sqlite3")
    op=journal.create(server="pc",tool="send",arguments={"token":"topsecret","to":"123"})
    assert op.arguments["token"]=="[REDACTED]"
    assert len(op.arguments_hash)==64
    journal.transition(op.operation_id,OperationState.AUTHORIZED)
    journal.transition(op.operation_id,OperationState.READY)
    journal.transition(op.operation_id,OperationState.RUNNING)
    journal.transition(op.operation_id,OperationState.SUCCEEDED,result={"ok":True})
    assert journal.get(op.operation_id).state==OperationState.SUCCEEDED

def test_invalid_state_transition_rejected(tmp_path):
    journal=SQLiteOperationJournal(tmp_path/"agent.sqlite3")
    op=journal.create(server="pc",tool="write",arguments={})
    with pytest.raises(OperationJournalError,match="Invalid operation transition"):
        journal.transition(op.operation_id,OperationState.SUCCEEDED)

def test_restart_marks_running_uncertain_and_invalidates_pending(tmp_path):
    journal=SQLiteOperationJournal(tmp_path/"agent.sqlite3")
    running=journal.create(server="pc",tool="write",arguments={})
    journal.transition(running.operation_id,OperationState.AUTHORIZED)
    journal.transition(running.operation_id,OperationState.READY)
    journal.transition(running.operation_id,OperationState.RUNNING)
    pending=journal.create(server="calendar",tool="create",arguments={})
    journal.transition(pending.operation_id,OperationState.AUTHORIZED)
    journal.transition(pending.operation_id,OperationState.PENDING_CONFIRMATION)
    recovered=journal.recover_after_restart()
    assert {op.operation_id:op.state for op in recovered}=={running.operation_id:OperationState.UNCERTAIN,pending.operation_id:OperationState.CANCELLED}

def test_idempotency_key_unique(tmp_path):
    journal=SQLiteOperationJournal(tmp_path/"agent.sqlite3")
    journal.create(server="pc",tool="read",arguments={},idempotency_key="same")
    with pytest.raises(OperationJournalError,match="Idempotency key"):
        journal.create(server="pc",tool="read",arguments={},idempotency_key="same")

def test_audit_engine_persists_redacted_event(tmp_path):
    import json, sqlite3
    from troko_agent.security import AuditEngine
    db=tmp_path/"agent.sqlite3"; audit=AuditEngine(db)
    event_id=audit.record("tool_called",operation_id="op-1",details={"api_key":"secret","ok":True})
    with sqlite3.connect(db) as connection:
        row=connection.execute("SELECT id,details_json FROM audit_events").fetchone()
    assert row[0]==event_id
    assert json.loads(row[1])["api_key"]=="[REDACTED]"


def test_confirmation_id_attaches_only_to_pending_operation(tmp_path):
    journal=SQLiteOperationJournal(tmp_path/"agent.sqlite3")
    op=journal.create(server="pc",tool="trash_file",arguments={"path":"/private/a"})
    journal.transition(op.operation_id,OperationState.AUTHORIZED)
    journal.transition(op.operation_id,OperationState.PENDING_CONFIRMATION)
    attached=journal.set_confirmation_id(op.operation_id,"act-123")
    assert attached.confirmation_id=="act-123"
    assert attached.arguments_hash==op.arguments_hash


def test_journal_accepts_sensitivity_redacted_arguments_without_changing_confirmation_hash(tmp_path):
    from troko_agent.security.confirmation import ConfirmationEngine

    journal = SQLiteOperationJournal(tmp_path / "agent.sqlite3")
    original = {"title": "Private meeting", "attendees": ["person@example.com"]}
    safe = {"title": "[REDACTED]", "attendees": "[REDACTED]"}

    operation = journal.create(
        server="calendar",
        tool="create_event",
        arguments=original,
        stored_arguments=safe,
    )

    assert operation.arguments == safe
    assert operation.arguments_hash == ConfirmationEngine.digest(original)
