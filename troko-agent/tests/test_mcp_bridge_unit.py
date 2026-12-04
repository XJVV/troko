"""Unit tests for troko_agent.mcp_bridge — tool mapping, lifecycle & call_tool."""

from __future__ import annotations

import json
import os
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from google.genai import types
from mcp.types import Tool as McpTool
from mcp.types import ToolAnnotations

from troko_agent.config import MCPServerConfig, Settings
from troko_agent.mcp_bridge import MCPBridge, _Connection


def _attach(
    bridge: MCPBridge, session: AsyncMock, *tool_names: str, server: str = "vitaos"
) -> _Connection:
    """Register a fake live server on *bridge* (what connect() does for real)."""
    cfg = MCPServerConfig(name=server, venv="/x/python", module="m", cwd="/x")
    conn = _Connection(cfg, AsyncExitStack(), session)
    bridge._connections.append(conn)
    for name in tool_names:
        bridge._routes[name] = (conn, name)
    return conn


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
            mcp_servers_file=tmp_path / "servers.json",  # absent -> vitaos fallback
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

        content = MagicMock()
        content.text = '{"path": "01 Inbox/Inbox - Test.md"}'
        result = MagicMock()
        result.is_error = False
        result.content = [content]

        session = AsyncMock()
        session.call_tool = AsyncMock(return_value=result)
        _attach(bridge, session, "capture_inbox")

        out = await bridge.call_tool("capture_inbox", {"title": "Test"})
        assert "01 Inbox" in out

    @pytest.mark.asyncio
    async def test_prefixes_error_when_is_error_true(self, sample_settings) -> None:
        """FastMCP returns ``is_error=True`` instead of raising on tool errors."""
        bridge = MCPBridge(sample_settings)

        content = MagicMock()
        content.text = "Error calling tool 'get_tasks_today': Obsidian unreachable"
        result = MagicMock()
        result.is_error = True
        result.content = [content]

        session = AsyncMock()
        session.call_tool = AsyncMock(return_value=result)
        _attach(bridge, session, "get_tasks_today")

        out = await bridge.call_tool("get_tasks_today", {})
        assert out.startswith("[ERROR]")
        assert "Obsidian unreachable" in out

    @pytest.mark.asyncio
    async def test_returns_error_when_session_none(self, sample_settings) -> None:
        bridge = MCPBridge(sample_settings)  # connect() never ran
        out = await bridge.call_tool("anything", {})
        assert out.startswith("[ERROR]")

    @pytest.mark.asyncio
    async def test_returns_error_for_unknown_tool(self, sample_settings) -> None:
        bridge = MCPBridge(sample_settings)
        _attach(bridge, AsyncMock(), "capture_inbox")
        out = await bridge.call_tool("nonexistent", {})
        assert "[ERROR]" in out and "Unknown tool" in out

    @pytest.mark.asyncio
    async def test_returns_error_on_exception(self, sample_settings) -> None:
        bridge = MCPBridge(sample_settings)
        session = AsyncMock()
        session.call_tool = AsyncMock(side_effect=ConnectionRefusedError("Obsidian is closed"))
        _attach(bridge, session, "capture_inbox")
        out = await bridge.call_tool("capture_inbox", {"title": "X"})
        assert "[ERROR]" in out
        assert "Obsidian" in out


# ── multi-server ───────────────────────────────────────────────────────


def _mcp_tool(name: str, annotations: ToolAnnotations | None = None) -> McpTool:
    return McpTool(
        name=name,
        description=f"{name} tool",
        inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        annotations=annotations,
    )


@pytest.fixture()
def multi(tmp_path: Path, sample_settings):
    """Build a bridge from a servers.json whose ``_open`` is faked per server."""

    def build(servers: list[dict], tools_by_server: dict[str, list[str]], broken=()):
        entries = [
            {"venv": "/x/python", "module": "m", "cwd": "/x", **server} for server in servers
        ]
        path = tmp_path / "servers.json"
        path.write_text(json.dumps({"servers": entries}))
        sample_settings.mcp_servers_file = path
        bridge = MCPBridge(sample_settings)
        opened: list[str] = []
        closed: list[str] = []

        async def fake_open(cfg: MCPServerConfig) -> _Connection:
            opened.append(cfg.name)
            if cfg.name in broken:
                raise FileNotFoundError(f"no existe {cfg.venv}")
            stack = AsyncExitStack()
            stack.push_async_callback(_record(closed, cfg.name))
            tools = [_mcp_tool(n) for n in tools_by_server[cfg.name]]
            return _Connection(cfg, stack, AsyncMock(), tools)

        bridge._open = fake_open  # type: ignore[method-assign]
        return bridge, opened, closed

    return build


def _record(log: list[str], name: str):
    async def _cb() -> None:
        log.append(name)

    return _cb


def _names(tools: list[types.Tool]) -> list[str]:
    return [d.name for t in tools for d in t.function_declarations]


class TestMultiServer:
    @pytest.mark.asyncio
    async def test_combines_tools_from_all_servers_with_flat_names(self, multi) -> None:
        bridge, opened, _ = multi(
            [{"name": "vitaos"}, {"name": "pc"}],
            {"vitaos": ["capture_inbox"], "pc": ["open_app", "move_file"]},
        )
        tools = await bridge.connect()

        assert opened == ["vitaos", "pc"]
        assert _names(tools) == ["capture_inbox", "open_app", "move_file"]
        assert bridge.failed_servers == {}

    @pytest.mark.asyncio
    async def test_routes_each_call_to_the_owning_server(self, multi) -> None:
        bridge, _, _ = multi(
            [{"name": "vitaos"}, {"name": "pc"}],
            {"vitaos": ["capture_inbox"], "pc": ["open_app"]},
        )
        await bridge.connect()
        for conn in bridge._connections:
            conn.session.call_tool = AsyncMock(
                return_value=MagicMock(is_error=False, content=[MagicMock(text=conn.config.name)])
            )

        assert await bridge.call_tool("open_app", {"app": "obsidian"}) == "pc"
        assert await bridge.call_tool("capture_inbox", {"title": "x"}) == "vitaos"
        bridge._connections[1].session.call_tool.assert_awaited_once_with(
            "open_app", {"app": "obsidian"}
        )

    @pytest.mark.asyncio
    async def test_name_collision_prefixes_only_the_later_server(self, multi) -> None:
        bridge, _, _ = multi(
            [{"name": "vitaos"}, {"name": "pc"}],
            {"vitaos": ["search", "capture_inbox"], "pc": ["search", "open_app"]},
        )
        tools = await bridge.connect()

        assert _names(tools) == ["search", "capture_inbox", "pc__search", "open_app"]

        for conn in bridge._connections:
            conn.session.call_tool = AsyncMock(
                return_value=MagicMock(is_error=False, content=[MagicMock(text=conn.config.name)])
            )
        assert await bridge.call_tool("search", {}) == "vitaos"
        assert await bridge.call_tool("pc__search", {}) == "pc"
        # the prefixed alias is only a Gemini-facing name: the server gets the real one
        bridge._connections[1].session.call_tool.assert_awaited_once_with("search", {})

    @pytest.mark.asyncio
    async def test_disabled_server_is_never_started_nor_reported(self, multi) -> None:
        bridge, opened, _ = multi(
            [{"name": "vitaos"}, {"name": "pc", "enabled": False}],
            {"vitaos": ["capture_inbox"], "pc": ["open_app"]},
        )
        tools = await bridge.connect()

        assert opened == ["vitaos"]
        assert _names(tools) == ["capture_inbox"]
        assert bridge.failed_servers == {}

    @pytest.mark.asyncio
    async def test_failed_server_is_isolated_and_reported(self, multi) -> None:
        bridge, opened, _ = multi(
            [{"name": "pc"}, {"name": "vitaos"}],
            {"vitaos": ["capture_inbox"]},
            broken={"pc"},
        )
        tools = await bridge.connect()

        assert opened == ["pc", "vitaos"]
        assert _names(tools) == ["capture_inbox"]
        assert list(bridge.failed_servers) == ["pc"]
        assert "FileNotFoundError" in bridge.failed_servers["pc"]

    @pytest.mark.asyncio
    async def test_raises_when_every_enabled_server_fails(self, multi) -> None:
        bridge, _, _ = multi(
            [{"name": "vitaos"}, {"name": "pc"}], {}, broken={"vitaos", "pc"}
        )
        with pytest.raises(RuntimeError, match="vitaos.*pc"):
            await bridge.connect()
        await bridge.close()  # must be safe after a failed connect

    @pytest.mark.asyncio
    async def test_no_enabled_servers_means_no_tools_and_no_error(self, multi) -> None:
        bridge, opened, _ = multi([{"name": "pc", "enabled": False}], {})
        assert await bridge.connect() == []
        assert opened == []

    @pytest.mark.asyncio
    async def test_connecting_twice_reconnects_instead_of_duplicating_servers(self, multi) -> None:
        bridge, opened, closed = multi(
            [{"name": "vitaos"}, {"name": "pc"}], {"vitaos": ["a"], "pc": ["b"]}
        )
        await bridge.connect()
        tools = await bridge.connect()

        assert closed == ["pc", "vitaos"]  # the first set was shut down, newest first
        assert opened == ["vitaos", "pc", "vitaos", "pc"]
        assert len(bridge._connections) == 2
        assert _names(tools) == ["a", "b"]  # still flat names: no self-collision prefixes

    @pytest.mark.asyncio
    async def test_close_shuts_servers_down_in_reverse_order(self, multi) -> None:
        bridge, _, closed = multi(
            [{"name": "vitaos"}, {"name": "pc"}, {"name": "memory"}],
            {"vitaos": ["a"], "pc": ["b"], "memory": ["c"]},
        )
        await bridge.connect()
        await bridge.close()

        assert closed == ["memory", "pc", "vitaos"]
        assert await bridge.call_tool("a", {}) == "[ERROR] MCP session not initialised."

    @pytest.mark.asyncio
    async def test_close_keeps_going_if_one_server_fails_to_close(self, multi) -> None:
        bridge, _, closed = multi(
            [{"name": "vitaos"}, {"name": "pc"}], {"vitaos": ["a"], "pc": ["b"]}
        )
        await bridge.connect()

        async def boom() -> None:
            raise RuntimeError("no cierra")

        bridge._connections[1].stack.push_async_callback(boom)
        await bridge.close()

        assert closed == ["pc", "vitaos"]  # pc's own callback still ran, then vitaos

    def test_bad_servers_json_fails_at_construction(self, tmp_path: Path, sample_settings) -> None:
        from troko_agent.config import ConfigError

        bad = tmp_path / "servers.json"
        bad.write_text("{ no es json")
        sample_settings.mcp_servers_file = bad
        with pytest.raises(ConfigError):
            MCPBridge(sample_settings)



# ── confirmation flag (MCP destructiveHint) ───────────────────────────


class TestRequiresConfirmation:
    @staticmethod
    def _bridge(sample_settings, *tools: McpTool, server: str = "pc") -> MCPBridge:
        bridge = MCPBridge(sample_settings)
        cfg = MCPServerConfig(name=server, venv="/x/python", module="m", cwd="/x")
        bridge._register(_Connection(cfg, AsyncExitStack(), AsyncMock(), list(tools)))
        return bridge

    def test_only_tools_the_server_explicitly_marked_destructive_need_confirmation(
        self, sample_settings
    ) -> None:
        bridge = self._bridge(
            sample_settings,
            _mcp_tool("trash_file", ToolAnnotations(destructive_hint=True)),
            _mcp_tool("list_dir"),  # no annotations at all
            _mcp_tool("find_files", ToolAnnotations(read_only_hint=True)),
            _mcp_tool("odd", ToolAnnotations(destructive_hint=False)),
        )

        assert bridge.requires_confirmation("trash_file") is True
        for name in ("list_dir", "find_files", "odd", "inexistente"):
            assert bridge.requires_confirmation(name) is False

    def test_untyped_tool_objects_never_trigger_confirmation(self, sample_settings) -> None:
        loose = SimpleNamespace(
            name="x", description="d", input_schema=None, annotations=MagicMock()
        )
        bridge = self._bridge(sample_settings, loose)  # annotations is a MagicMock

        assert not bridge._confirm

    def test_the_flag_follows_the_exposed_name_when_a_collision_adds_a_prefix(
        self, sample_settings
    ) -> None:
        bridge = MCPBridge(sample_settings)
        for server, tool in (
            ("vitaos", _mcp_tool("delete", None)),
            ("pc", _mcp_tool("delete", ToolAnnotations(destructive_hint=True))),
        ):
            cfg = MCPServerConfig(name=server, venv="/x/python", module="m", cwd="/x")
            bridge._register(_Connection(cfg, AsyncExitStack(), AsyncMock(), [tool]))

        assert bridge.requires_confirmation("delete") is False  # vitaos's own, harmless
        assert bridge.requires_confirmation("pc__delete") is True

    @pytest.mark.asyncio
    async def test_close_forgets_the_flags(self, sample_settings) -> None:
        bridge = self._bridge(
            sample_settings, _mcp_tool("trash_file", ToolAnnotations(destructive_hint=True))
        )

        await bridge.close()

        assert bridge.requires_confirmation("trash_file") is False
