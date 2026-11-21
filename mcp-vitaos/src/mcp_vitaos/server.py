import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastmcp import FastMCP

from mcp_vitaos.config import get_settings
from mcp_vitaos.models.inbox import InboxCaptureInput
from mcp_vitaos.models.projects import ProjectStatusInput
from mcp_vitaos.models.search import SearchInput
from mcp_vitaos.models.study import (
    ConfirmStudyRecordInput,
    DiscardStudyRecordInput,
    StudyRecordInput,
    StudySessionInput,
)
from mcp_vitaos.obsidian_client import ObsidianClient
from mcp_vitaos.tools.inbox import capture_inbox as domain_capture_inbox
from mcp_vitaos.tools.projects import get_project_status as domain_get_project_status
from mcp_vitaos.tools.search import search_knowledge as domain_search_knowledge
from mcp_vitaos.tools.study import (
    confirm_study_record as domain_confirm_study_record,
)
from mcp_vitaos.tools.study import (
    discard_study_record as domain_discard_study_record,
)
from mcp_vitaos.tools.study import (
    save_study_record as domain_save_study_record,
)
from mcp_vitaos.tools.study import (
    start_study_session as domain_start_study_session,
)
from mcp_vitaos.tools.tasks import get_tasks_today as domain_get_tasks_today

logger = logging.getLogger("mcp_vitaos")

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


@asynccontextmanager
async def app_lifespan(server: FastMCP) -> AsyncIterator[None]:
    # Startup: ensure client is instantiated and verify connectivity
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
        # Shutdown: close client connections
        global _client
        if _client is not None:
            await _client.close()
            _client = None


mcp = FastMCP("MCP VitaOS", lifespan=app_lifespan)


@mcp.tool()
async def capture_inbox(title: str, body: str = "", context: str = "") -> str:
    """Capture a new note or idea into 01 Inbox/."""
    client = get_client()
    inp = InboxCaptureInput(title=title, body=body, context=context)
    res = await domain_capture_inbox(inp, client)
    return res.model_dump_json(indent=2)


@mcp.tool()
async def get_tasks_today() -> str:
    """Get all pending tasks due today or scheduled on or before today."""
    client = get_client()
    res = await domain_get_tasks_today(client)
    return res.model_dump_json(indent=2)


@mcp.tool()
async def get_project_status(project_name: str) -> str:
    """Get the current status, metadata, and tasks of a project in 03 Projects/."""
    client = get_client()
    inp = ProjectStatusInput(project_name=project_name)
    res = await domain_get_project_status(inp, client)
    return res.model_dump_json(indent=2)


@mcp.tool()
async def search_knowledge(query: str, max_results: int = 10) -> str:
    """Search notes and references across the VitaOS vault."""
    client = get_client()
    inp = SearchInput(query=query, max_results=max_results)
    res = await domain_search_knowledge(inp, client)
    return res.model_dump_json(indent=2)


@mcp.tool()
async def start_study_session(subject: str, duration_minutes: int = 25) -> str:
    """Start a timed study session for a subject."""
    inp = StudySessionInput(subject=subject, duration_minutes=duration_minutes)
    res = await domain_start_study_session(inp)
    return res.model_dump_json(indent=2)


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
    """Save a study record to the staging area for user confirmation."""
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
    res = await domain_save_study_record(inp, settings, client)
    return res.model_dump_json(indent=2)


@mcp.tool()
async def confirm_study_record(staging_path: str) -> str:
    """Confirm a staged study record and move it to 04 Estudios/."""
    client = get_client()
    settings = get_settings()
    inp = ConfirmStudyRecordInput(staging_path=staging_path)
    res = await domain_confirm_study_record(inp, settings, client)
    return res.model_dump_json(indent=2)


@mcp.tool()
async def discard_study_record(staging_path: str) -> str:
    """Discard and delete a staged draft study record."""
    inp = DiscardStudyRecordInput(staging_path=staging_path)
    res = await domain_discard_study_record(inp)
    return res.model_dump_json(indent=2)


if __name__ == "__main__":
    mcp.run()
