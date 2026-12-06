"""Shared test fixtures — no hardware, no network, no API keys."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from mcp.types import Tool as McpTool
from troko_agent.config import Settings

# ── Settings fixture ───────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _isolate_settings_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ignore real env vars so tests see the defaults, not the developer's setup."""
    for field in Settings.model_fields:
        monkeypatch.delenv(field.upper(), raising=False)


@pytest.fixture()
def sample_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Return a ``Settings`` with safe test defaults."""
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    # Test-only wildcard policy is isolated in tmp_path; production policy remains
    # explicit per server/tool and default-deny.
    (tmp_path / "security.json").write_text(
        json.dumps({"version": 1, "tools": {}, "granted_permissions": []}),
        encoding="utf-8",
    )
    (tmp_path / "policies.json").write_text(
        json.dumps({"version": 1, "default": "deny", "rules": [
            {"id": "test-vitaos", "server": "vitaos", "tool": "*", "allow": True,
             "permissions": [], "max_risk": "high", "max_sensitivity": "personal",
             "operation_types": ["read", "write", "delete", "communicate", "execute"]},
            {"id": "test-pc", "server": "pc", "tool": "*", "allow": True,
             "permissions": [], "max_risk": "high", "max_sensitivity": "personal",
             "operation_types": ["read", "write", "delete", "communicate", "execute"]}
        ]}),
        encoding="utf-8",
    )
    return Settings(
        _env_file=None,  # never read the real .env
        mcp_servers_file=tmp_path / "servers.json",  # absent -> vitaos fallback
        agent_db_path=tmp_path / "agent.sqlite3",
        gemini_api_key="test-key-not-real",
        piper_model=tmp_path / "fake.onnx",
        mcp_server_venv=tmp_path / "python",
        mcp_server_cwd=tmp_path,
        mcp_server_src=tmp_path / "src",
    )


# ── Real mcp.types.Tool fixtures ───────────────────────────────────────


def _make_mcp_tool(
    name: str,
    description: str,
    input_schema: dict,
) -> McpTool:
    return McpTool(
        name=name,
        description=description,
        inputSchema=input_schema,
    )


FAKE_MCP_TOOLS = [
    _make_mcp_tool(
        "capture_inbox",
        "Capture a new note or idea into 01 Inbox/.",
        {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "body": {"default": "", "type": "string"},
                "context": {"default": "", "type": "string"},
            },
            "required": ["title"],
            "additionalProperties": False,
        },
    ),
    _make_mcp_tool(
        "get_tasks_today",
        "Get all pending tasks due today or scheduled on or before today.",
        {"type": "object", "properties": {}, "additionalProperties": False},
    ),
    _make_mcp_tool(
        "get_project_status",
        "Get the current status, metadata, and tasks of a project in 03 Projects/.",
        {
            "type": "object",
            "properties": {"project_name": {"type": "string"}},
            "required": ["project_name"],
            "additionalProperties": False,
        },
    ),
    _make_mcp_tool(
        "search_knowledge",
        "Search notes and references across the VitaOS vault.",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "max_results": {"default": 10, "type": "integer"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    ),
    _make_mcp_tool(
        "start_study_session",
        "Start a timed study session for a subject.",
        {
            "type": "object",
            "properties": {
                "subject": {"type": "string"},
                "duration_minutes": {"default": 25, "type": "integer"},
            },
            "required": ["subject"],
            "additionalProperties": False,
        },
    ),
    _make_mcp_tool(
        "save_study_record",
        "Save a study record to the staging area for user confirmation.",
        {
            "type": "object",
            "properties": {
                "subject": {"type": "string"},
                "hours": {"type": "number"},
                "difficulty": {"type": "integer"},
                "performance": {"type": "integer"},
                "activity": {"default": "", "type": "string"},
                "result": {"default": "", "type": "string"},
                "understood": {"default": "", "type": "string"},
                "not_understood": {"default": "", "type": "string"},
                "next_step": {"default": "", "type": "string"},
                "session_id": {
                    "anyOf": [{"type": "string"}, {"type": "null"}],
                    "default": None,
                },
            },
            "required": ["subject", "hours", "difficulty", "performance"],
            "additionalProperties": False,
        },
    ),
    _make_mcp_tool(
        "confirm_study_record",
        "Confirm a staged study record and move it to 04 Estudios/.",
        {
            "type": "object",
            "properties": {"staging_path": {"type": "string"}},
            "required": ["staging_path"],
            "additionalProperties": False,
        },
    ),
    _make_mcp_tool(
        "discard_study_record",
        "Discard and delete a staged draft study record.",
        {
            "type": "object",
            "properties": {"staging_path": {"type": "string"}},
            "required": ["staging_path"],
            "additionalProperties": False,
        },
    ),
]


@pytest.fixture()
def fake_mcp_tools() -> list[McpTool]:
    """The 8 ``mcp.types.Tool`` objects matching MCP VitaOS."""
    return list(FAKE_MCP_TOOLS)


@pytest.fixture()
def mock_mcp_session(fake_mcp_tools: list[McpTool]) -> AsyncMock:
    """Return a mocked ``ClientSession`` exposing the 8 VitaOS tools."""
    session = AsyncMock()
    session.initialize = AsyncMock()
    list_result = MagicMock()
    list_result.tools = fake_mcp_tools
    session.list_tools = AsyncMock(return_value=list_result)
    return session


# ── Mock Gemini response builder ───────────────────────────────────────


def make_gemini_response(
    *,
    text: str | None = None,
    function_calls: list[tuple[str, dict]] | None = None,
) -> MagicMock:
    """Build a mock ``GenerateContentResponse``."""
    parts: list[MagicMock] = []

    if function_calls:
        for fc_name, fc_args in function_calls:
            fc = MagicMock()
            fc.name = fc_name
            fc.args = fc_args
            part = MagicMock()
            part.function_call = fc
            part.text = None
            parts.append(part)

    if text is not None:
        part = MagicMock()
        part.function_call = None
        part.text = text
        parts.append(part)

    candidate = MagicMock()
    candidate.content.parts = parts
    response = MagicMock()
    response.candidates = [candidate]
    return response
