"""Unit tests for troko_agent.mcp_bridge — tool mapping, lifecycle & call_tool."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from google.genai import types

from troko_agent.config import Settings
from troko_agent.mcp_bridge import MCPBridge


# ── _convert_schema ────────────────────────────────────────────────────


class TestConvertSchema:
    def test_converts_string_property(self, sample_settings) -> None:
        bridge = MCPBridge(sample_settings)
        schema = bridge._convert_schema(
            {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "A title"},
                },
                "required": ["title"],
            }
        )
        assert schema is not None
        assert isinstance(schema, types.Schema)
        assert schema.properties["title"].type == types.Type.STRING

    def test_returns_none_for_empty_properties(self, sample_settings) -> None:
        bridge = MCPBridge(sample_settings)
        assert bridge._convert_schema({"type": "object", "properties": {}}) is None

    def test_returns_none_for_empty_dict(self, sample_settings) -> None:
        bridge = MCPBridge(sample_settings)
        assert bridge._convert_schema({}) is None

    def test_returns_none_for_none_input(self, sample_settings) -> None:
        bridge = MCPBridge(sample_settings)
        assert bridge._convert_schema(None) is None

    def test_preserves_required_list(self, sample_settings) -> None:
        bridge = MCPBridge(sample_settings)
        schema = bridge._convert_schema(
            {
                "type": "object",
                "properties": {
                    "a": {"type": "string"},
                    "b": {"type": "integer"},
                },
                "required": ["a"],
            }
        )
        assert schema is not None
        assert schema.required == ["a"]

    def test_handles_multiple_types(self, sample_settings) -> None:
        bridge = MCPBridge(sample_settings)
        schema = bridge._convert_schema(
            {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "count": {"type": "integer"},
                    "score": {"type": "number"},
                    "active": {"type": "boolean"},
                },
                "required": [],
            }
        )
        assert schema is not None
        assert len(schema.properties) == 4
        assert schema.properties["count"].type == types.Type.INTEGER
        assert schema.properties["score"].type == types.Type.NUMBER
        assert schema.properties["active"].type == types.Type.BOOLEAN

    def test_handles_anyof_nullable_property(self, sample_settings) -> None:
        """FastMCP emits ``anyOf`` for ``str | None`` / ``int | None``."""
        bridge = MCPBridge(sample_settings)
        schema = bridge._convert_schema(
            {
                "type": "object",
                "properties": {
                    "session_id": {
                        "anyOf": [{"type": "string"}, {"type": "null"}],
                        "default": None,
                    },
                    "limit": {
                        "anyOf": [{"type": "integer"}, {"type": "null"}],
                        "default": None,
                    },
                },
            }
        )
        assert schema is not None
        assert schema.properties["session_id"].type == types.Type.STRING
        assert schema.properties["session_id"].nullable is True
        assert schema.properties["limit"].type == types.Type.INTEGER
        assert schema.properties["limit"].nullable is True

    def test_handles_array_with_items(self, sample_settings) -> None:
        bridge = MCPBridge(sample_settings)
        schema = bridge._convert_schema(
            {
                "type": "object",
                "properties": {
                    "tags": {"type": "array", "items": {"type": "string"}},
                },
            }
        )
        assert schema is not None
        assert schema.properties["tags"].type == types.Type.ARRAY
        assert schema.properties["tags"].items is not None
        assert schema.properties["tags"].items.type == types.Type.STRING


# ── _map_tools ─────────────────────────────────────────────────────────


class TestMapTools:
    def test_maps_all_8_tools(self, sample_settings, fake_mcp_tools) -> None:
        bridge = MCPBridge(sample_settings)
        tools = bridge._map_tools(fake_mcp_tools)

        assert len(tools) == 1
        decls = tools[0].function_declarations
        assert len(decls) == 8

    def test_preserves_tool_names(self, sample_settings, fake_mcp_tools) -> None:
        bridge = MCPBridge(sample_settings)
        tools = bridge._map_tools(fake_mcp_tools)
        names = {d.name for d in tools[0].function_declarations}
        expected = {
            "capture_inbox",
            "get_tasks_today",
            "get_project_status",
            "search_knowledge",
            "start_study_session",
            "save_study_record",
            "confirm_study_record",
            "discard_study_record",
        }
        assert names == expected

    def test_preserves_descriptions(self, sample_settings, fake_mcp_tools) -> None:
        bridge = MCPBridge(sample_settings)
        tools = bridge._map_tools(fake_mcp_tools)
        descs = {d.name: d.description for d in tools[0].function_declarations}
        assert "01 Inbox" in descs["capture_inbox"]

    def test_parameterless_tool_has_no_schema(self, sample_settings, fake_mcp_tools) -> None:
        bridge = MCPBridge(sample_settings)
        tools = bridge._map_tools(fake_mcp_tools)
        decl_map = {d.name: d for d in tools[0].function_declarations}
        assert decl_map["get_tasks_today"].parameters is None

    def test_save_study_record_session_id_is_nullable_string(
        self, sample_settings, fake_mcp_tools
    ) -> None:
        bridge = MCPBridge(sample_settings)
        tools = bridge._map_tools(fake_mcp_tools)
        decl_map = {d.name: d for d in tools[0].function_declarations}
        session_schema = decl_map["save_study_record"].parameters.properties["session_id"]
        assert session_schema.type == types.Type.STRING
        assert session_schema.nullable is True


# ── connect / close ────────────────────────────────────────────────────


class TestLifecycle:
    @pytest.mark.asyncio
    async def test_connect_preserves_venv_symlink(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_mcp_session
    ) -> None:
        """``connect()`` must use abspath, not resolve() that dereferences .venv symlink."""
        real_python = tmp_path / "sys_python3"
        real_python.write_text("#!/bin/sh\n")
        venv_bin = tmp_path / "mcp" / ".venv" / "bin"
        venv_bin.mkdir(parents=True)
        venv_python = venv_bin / "python"
        venv_python.symlink_to(real_python)

        monkeypatch.setenv("GEMINI_API_KEY", "fake")
        settings = Settings(
            _env_file=None,
            gemini_api_key="fake",
            piper_model=tmp_path / "fake.onnx",
            mcp_server_venv=venv_python,
            mcp_server_cwd=tmp_path / "mcp",
            mcp_server_src=tmp_path / "mcp" / "src",
        )

        captured_params = {}

        @asynccontextmanager
        async def fake_stdio(params):
            captured_params["params"] = params
            yield (MagicMock(), MagicMock())

        @asynccontextmanager
        async def fake_session(read, write):
            yield mock_mcp_session

        bridge = MCPBridge(settings)
        with (
            patch("troko_agent.mcp_bridge.stdio_client", side_effect=fake_stdio),
            patch("troko_agent.mcp_bridge.ClientSession", side_effect=fake_session),
        ):
            tools = await bridge.connect()
            try:
                assert len(tools[0].function_declarations) == 8
                assert captured_params["params"].command == os.path.abspath(venv_python)
                assert captured_params["params"].command != str(real_python)
                assert captured_params["params"].args == ["-m", "mcp_vitaos.server"]
                assert captured_params["params"].env["PYTHONPATH"] == os.path.abspath(
                    tmp_path / "mcp" / "src"
                )
            finally:
                await bridge.close()


# ── call_tool ──────────────────────────────────────────────────────────


class TestCallTool:
    @pytest.mark.asyncio
    async def test_returns_text_on_success(self, sample_settings) -> None:
        bridge = MCPBridge(sample_settings)
        bridge._tool_names = {"capture_inbox"}

        content = MagicMock()
        content.text = '{"path": "01 Inbox/Inbox - Test.md"}'
        result = MagicMock()
        result.is_error = False
        result.content = [content]

        bridge._session = AsyncMock()
        bridge._session.call_tool = AsyncMock(return_value=result)

        out = await bridge.call_tool("capture_inbox", {"title": "Test"})
        assert "01 Inbox" in out

    @pytest.mark.asyncio
    async def test_prefixes_error_when_is_error_true(self, sample_settings) -> None:
        """FastMCP returns ``is_error=True`` instead of raising on tool errors."""
        bridge = MCPBridge(sample_settings)
        bridge._tool_names = {"get_tasks_today"}

        content = MagicMock()
        content.text = "Error calling tool 'get_tasks_today': Obsidian unreachable"
        result = MagicMock()
        result.is_error = True
        result.content = [content]

        bridge._session = AsyncMock()
        bridge._session.call_tool = AsyncMock(return_value=result)

        out = await bridge.call_tool("get_tasks_today", {})
        assert out.startswith("[ERROR]")
        assert "Obsidian unreachable" in out

    @pytest.mark.asyncio
    async def test_returns_error_when_session_none(self, sample_settings) -> None:
        bridge = MCPBridge(sample_settings)
        bridge._session = None
        out = await bridge.call_tool("anything", {})
        assert out.startswith("[ERROR]")

    @pytest.mark.asyncio
    async def test_returns_error_for_unknown_tool(self, sample_settings) -> None:
        bridge = MCPBridge(sample_settings)
        bridge._session = AsyncMock()
        bridge._tool_names = {"capture_inbox"}
        out = await bridge.call_tool("nonexistent", {})
        assert "[ERROR]" in out and "Unknown tool" in out

    @pytest.mark.asyncio
    async def test_returns_error_on_exception(self, sample_settings) -> None:
        bridge = MCPBridge(sample_settings)
        bridge._tool_names = {"capture_inbox"}
        bridge._session = AsyncMock()
        bridge._session.call_tool = AsyncMock(
            side_effect=ConnectionRefusedError("Obsidian is closed")
        )
        out = await bridge.call_tool("capture_inbox", {"title": "X"})
        assert "[ERROR]" in out
        assert "Obsidian" in out
