import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastmcp import FastMCP
from pydantic import BaseModel

from mcp_vitaos.config import get_settings
from mcp_vitaos.models.common import ObsidianAPIError, VitaOSToolError
from mcp_vitaos.models.inbox import InboxCaptureInput, InboxReportInput
from mcp_vitaos.models.projects import ProjectStatusInput
from mcp_vitaos.models.search import SearchInput
from mcp_vitaos.models.study import (
    ConfirmStudyRecordInput,
    DiscardStudyRecordInput,
    StudyRecordInput,
    StudyRecordsListInput,
    StudySessionInput,
)
from mcp_vitaos.models.vault import ReadNoteInput, VaultListInput
from mcp_vitaos.obsidian_client import ObsidianClient
from mcp_vitaos.tools.inbox import capture_inbox as domain_capture_inbox
from mcp_vitaos.tools.inbox import create_inbox_report as domain_create_inbox_report
from mcp_vitaos.tools.projects import get_project_status as domain_get_project_status
from mcp_vitaos.tools.projects import list_projects as domain_list_projects
from mcp_vitaos.tools.search import search_knowledge as domain_search_knowledge
from mcp_vitaos.tools.study import (
    _authorized_records_dir,
    cleanup_stale_records,
)
from mcp_vitaos.tools.study import (
    confirm_study_record as domain_confirm_study_record,
)
from mcp_vitaos.tools.study import (
    discard_study_record as domain_discard_study_record,
)
from mcp_vitaos.tools.study import (
    list_study_records as domain_list_study_records,
)
from mcp_vitaos.tools.study import (
    save_study_record as domain_save_study_record,
)
from mcp_vitaos.tools.study import (
    start_study_session as domain_start_study_session,
)
from mcp_vitaos.tools.tasks import get_tasks_today as domain_get_tasks_today
from mcp_vitaos.tools.vault import list_vault as domain_list_vault
from mcp_vitaos.tools.vault import read_note as domain_read_note

logger = logging.getLogger("mcp_vitaos")

READ_ONLY = {"readOnlyHint": True, "destructiveHint": False}
DESTRUCTIVE = {"readOnlyHint": False, "destructiveHint": True}

_client: ObsidianClient | None = None


def get_client() -> ObsidianClient:
    global _client
    if _client is None:
        settings = get_settings()
        _client = ObsidianClient(
            base_url=settings.obsidian_base_url,
            api_key=settings.obsidian_api_key,
        )
    return _client


async def _run_tool(call: Callable[[], Awaitable[BaseModel]]) -> str:
    """Execute a domain coroutine and turn expected Obsidian/domain errors into actionable JSON."""
    try:
        res = await call()
        return res.model_dump_json(indent=2)
    except ObsidianAPIError as exc:
        if exc.status_code == 0:
            return json.dumps(
                {
                    "ok": False,
                    "error_code": "obsidian_unreachable",
                    "error": "Obsidian Local REST API no responde (¿está cerrado?).",
                    "hint": (
                        "Abre 'obsidian' con open_target y reintenta, o usa list_dir / "
                        "read_text_file sobre ~/Documentos/VitaOS."
                    ),
                },
                ensure_ascii=False,
            )
        return json.dumps(
            {
                "ok": False,
                "error_code": f"obsidian_{exc.status_code}",
                "error": exc.message,
                "vault_path": exc.vault_path,
            },
            ensure_ascii=False,
        )
    except (VitaOSToolError, ValueError) as exc:
        tool_name = exc.tool_name if isinstance(exc, VitaOSToolError) else "validation"
        detail = exc.detail if isinstance(exc, VitaOSToolError) else str(exc)
        return json.dumps(
            {
                "ok": False,
                "error_code": "tool_error",
                "tool": tool_name,
                "error": detail,
            },
            ensure_ascii=False,
        )


@asynccontextmanager
async def app_lifespan(server: FastMCP) -> AsyncIterator[None]:
    settings = get_settings()
    try:
        records_dir = _authorized_records_dir(settings)
        cleanup_stale_records(records_dir, max_age_hours=24)
    except ValueError as exc:
        logger.warning("Skipping stale study draft cleanup: %s", exc)

    client = get_client()
    try:
        await client.get_status()
    except Exception as e:
        logger.warning(
            "Obsidian Local REST API is unreachable at startup (%s). "
            "Please ensure Obsidian is running with the Local REST API plugin enabled.",
            e,
        )
    try:
        yield
    finally:
        global _client
        if _client is not None:
            await _client.close()
            _client = None


mcp = FastMCP("MCP VitaOS", lifespan=app_lifespan)


@mcp.tool(annotations=READ_ONLY)
async def list_vault(path: str = "", depth: int = 2, max_entries: int = 120) -> str:
    """List folders and notes in the VitaOS vault (empty path = vault root)."""
    client = get_client()
    inp = VaultListInput(path=path, depth=depth, max_entries=max_entries)
    return await _run_tool(lambda: domain_list_vault(inp, client))


@mcp.tool(annotations=READ_ONLY)
async def read_note(path: str, max_chars: int = 6000, offset: int = 0) -> str:
    """Read a Markdown note from VitaOS (resolves names like 'Architecture.md')."""
    client = get_client()
    inp = ReadNoteInput(path=path, max_chars=max_chars, offset=offset)
    return await _run_tool(lambda: domain_read_note(inp, client))


@mcp.tool()
async def capture_inbox(title: str, body: str = "", context: str = "") -> str:
    """Capture a new note or idea into 01 Inbox/."""
    client = get_client()
    inp = InboxCaptureInput(title=title, body=body, context=context)
    return await _run_tool(lambda: domain_capture_inbox(inp, client))


@mcp.tool(annotations=READ_ONLY)
async def get_tasks_today() -> str:
    """Get pending tasks due today or scheduled on/before today."""
    client = get_client()
    return await _run_tool(lambda: domain_get_tasks_today(client))


@mcp.tool(annotations=READ_ONLY)
async def get_project_status(project_name: str) -> str:
    """Get status, metadata and tasks of a project in 03 Projects/."""
    client = get_client()
    inp = ProjectStatusInput(project_name=project_name)
    return await _run_tool(lambda: domain_get_project_status(inp, client))


@mcp.tool(annotations=READ_ONLY)
async def search_knowledge(query: str, max_results: int = 10) -> str:
    """Search notes and references across the VitaOS vault."""
    client = get_client()
    inp = SearchInput(query=query, max_results=max_results)
    return await _run_tool(lambda: domain_search_knowledge(inp, client))


@mcp.tool()
async def start_study_session(subject: str, duration_minutes: int = 25) -> str:
    """Start a timed study session for a subject."""
    inp = StudySessionInput(subject=subject, duration_minutes=duration_minutes)
    return await _run_tool(lambda: domain_start_study_session(inp))


@mcp.tool()
async def save_study_record(
    subject: str,
    hours: float,
    difficulty: int,
    performance: int,
    activity: str = "",
    result: str = "",
    understood: str = "",
    not_understood: str = "",
    next_step: str = "",
    session_id: str | None = None,
) -> str:
    """Save a study record draft to staging for user confirmation."""
    client = get_client()
    settings = get_settings()
    inp = StudyRecordInput(
        subject=subject,
        hours=hours,
        difficulty=difficulty,
        performance=performance,
        activity=activity,
        result=result,
        understood=understood,
        not_understood=not_understood,
        next_step=next_step,
        session_id=session_id,
    )
    return await _run_tool(lambda: domain_save_study_record(inp, settings, client))


@mcp.tool(annotations=DESTRUCTIVE)
async def confirm_study_record(staging_path: str) -> str:
    """Confirm a staged study record and move it to 04 Estudios/."""
    client = get_client()
    settings = get_settings()
    inp = ConfirmStudyRecordInput(staging_path=staging_path)
    return await _run_tool(lambda: domain_confirm_study_record(inp, settings, client))


@mcp.tool(annotations=DESTRUCTIVE)
async def discard_study_record(staging_path: str) -> str:
    """Discard and delete a staged draft study record."""
    settings = get_settings()
    inp = DiscardStudyRecordInput(staging_path=staging_path)
    return await _run_tool(lambda: domain_discard_study_record(inp, settings))


@mcp.tool(annotations=READ_ONLY)
async def list_projects() -> str:
    """List all projects and project folders in 03 Projects/."""
    client = get_client()
    return await _run_tool(lambda: domain_list_projects(client))


@mcp.tool(annotations=READ_ONLY)
async def list_study_records(
    subject: str | None = None,
    period: str | None = None,
    study: str | None = None,
    limit: int = 50,
) -> str:
    """List study records in 04 Estudios/ and active sessions with optional filters."""
    client = get_client()
    inp = StudyRecordsListInput(subject=subject, period=period, study=study, limit=limit)
    return await _run_tool(lambda: domain_list_study_records(inp, client))


@mcp.tool()
async def create_inbox_report(
    title: str,
    content: str,
    report_type: str = "report",
) -> str:
    """Create a structured Markdown report in 01 Inbox/ without overwriting."""
    client = get_client()
    inp = InboxReportInput(title=title, content=content, report_type=report_type)
    return await _run_tool(lambda: domain_create_inbox_report(inp, client))


if __name__ == "__main__":
    mcp.run()
