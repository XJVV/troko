"""Small execution wrapper enforcing journal state transitions around side effects."""
from __future__ import annotations
import asyncio
from typing import Any, Awaitable, Callable
from .journal import SQLiteOperationJournal
from .models import OperationRecord, OperationState

class OperationExecutor:
    def __init__(self, journal: SQLiteOperationJournal) -> None: self.journal=journal
    async def run(self, operation: OperationRecord, action: Callable[[], Awaitable[Any]]) -> Any:
        self.journal.transition(operation.operation_id, OperationState.RUNNING)
        try:
            result=await action()
        except BaseException as exc:
            # A cancelled coroutine may have performed the remote side effect already.
            target=OperationState.UNCERTAIN if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)) else OperationState.FAILED
            self.journal.transition(operation.operation_id,target,error=type(exc).__name__)
            raise
        self.journal.transition(operation.operation_id,OperationState.SUCCEEDED,result=result)
        return result
