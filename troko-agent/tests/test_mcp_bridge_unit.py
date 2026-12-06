
"""Unit tests for troko_agent.mcp.registry — tool discovery, compaction & EventBus."""

from __future__ import annotations

import asyncio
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
from troko_agent.config import ConfigError, MCPServerConfig, Settings
from troko_agent.core.events import EventBus, ToolEvent
from troko_agent.mcp.registry import (
    ToolRegistry,
    _Connection,
    _is_destructive,
    normalize_tool_name,
)


def _attach(
    registry: ToolRegistry,
    session: AsyncMock,
    *tool_names: str,
    server: str = "vitaos",
) -> _Connection:
    """Register a fake live server on the registry."""
    cfg = MCPServerConfig(name=server, venv="/x/python", module="m", cwd="/x")
    tools = [_mcp_tool(name) for name in tool_names]
    conn = _Connection(cfg, AsyncExitStack(), session, tools)
    registry._connections[server] = conn
    registry._register(conn)
    return conn


# ── _convert_schema ────────────────────────────────────────────────────


class TestConvertSchema:
    def test_converts_string_property(self, sample_settings) -> None:
        registry = ToolRegistry(sample_settings)
        schema = registry._convert_schema(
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
        registry = ToolRegistry(sample_settings)
        assert registry._convert_schema({"type": "object", "properties": {}}) is None

    def test_returns_none_for_empty_dict(self, sample_settings) -> None:
        registry = ToolRegistry(sample_settings)
        assert registry._convert_schema({}) is None

    def test_returns_none_for_none_input(self, sample_settings) -> None:
        registry = ToolRegistry(sample_settings)
        assert registry._convert_schema(None) is None

    def test_preserves_required_list(self, sample_settings) -> None:
        registry = ToolRegistry(sample_settings)
        schema = registry._convert_schema(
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
        registry = ToolRegistry(sample_settings)
        schema = registry._convert_schema(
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

    def test_handles_anyof_and_list_nullable_properties(self, sample_settings) -> None:
        """FastMCP emits ``anyOf`` or list types for ``str | None`` / ``int | None``."""
        registry = ToolRegistry(sample_settings)
        schema = registry._convert_schema(
            {
                "type": "object",
                "properties": {
                    "session_id": {
                        "anyOf": [{"type": "string"}, {"type": "null"}],
                        "default": None,
                    },
                    "limit": {
                        "type": ["integer", "null"],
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

    def test_handles_array_with_and_without_items(self, sample_settings) -> None:
        registry = ToolRegistry(sample_settings)
        schema = registry._convert_schema(
            {
                "type": "object",
                "properties": {
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "bare": {"type": "array"},
                },
            }
        )
        assert schema is not None
        assert schema.properties["tags"].type == types.Type.ARRAY
        assert schema.properties["tags"].items.type == types.Type.STRING
        assert schema.properties["bare"].type == types.Type.ARRAY
        assert schema.properties["bare"].items.type == types.Type.STRING


# ── tool registration & compaction ─────────────────────────────────────


class TestMapAndCompactTools:
    @staticmethod
    def _register_fake(sample_settings, fake_mcp_tools) -> ToolRegistry:
        registry = ToolRegistry(sample_settings)
        cfg = MCPServerConfig(name="vitaos", venv="/x/python", module="m", cwd="/x")
        registry._register(_Connection(cfg, AsyncExitStack(), AsyncMock(), fake_mcp_tools))
        return registry

    def test_maps_all_tools_for_google_and_openai(self, sample_settings, fake_mcp_tools) -> None:
        registry = self._register_fake(sample_settings, fake_mcp_tools)
        google_tools = registry.to_google_tools()
        openai_tools = registry.to_openai_tools(compact=True)

        assert len(google_tools) == 1
        assert len(google_tools[0].function_declarations) == len(fake_mcp_tools)
        assert len(openai_tools) == len(fake_mcp_tools)

    def test_preserves_tool_names_and_compact_openai_schemas(
        self, sample_settings, fake_mcp_tools
    ) -> None:
        registry = self._register_fake(sample_settings, fake_mcp_tools)
        google_decls = {
            d.name: d
            for d in registry.to_google_tools()[0].function_declarations
        }
        assert set(google_decls) == {
            "capture_inbox",
            "get_tasks_today",
            "get_project_status",
            "search_knowledge",
            "start_study_session",
            "save_study_record",
            "confirm_study_record",
            "discard_study_record",
        }
        assert google_decls["get_tasks_today"].parameters is None
        session_schema = google_decls["save_study_record"].parameters.properties["session_id"]
        assert session_schema.type == types.Type.STRING
        assert session_schema.nullable is True

        # Compact OpenAI schema strips empty descriptions & nullable becomes union.
        save_oai = next(
            t
            for t in registry.to_openai_tools(compact=True)
            if t["function"]["name"] == "save_study_record"
        )
        props = save_oai["function"]["parameters"]["properties"]
        assert props["session_id"]["type"] == ["string", "null"]
        assert "description" not in props["subject"]

    def test_search_tools_ranks_relevant_capabilities_without_changing_catalog(
        self, sample_settings, fake_mcp_tools
    ) -> None:
        registry = self._register_fake(sample_settings, fake_mcp_tools)
        results = registry.search_tools("guardar registro de estudio", limit=3)
        assert results and results[0].exposed_name in {
            "save_study_record",
            "confirm_study_record",
        }
        assert len(registry.specs) == len(fake_mcp_tools)

    def test_tool_view_exposes_only_selected_schemas_plus_discovery(
        self, sample_settings, fake_mcp_tools
    ) -> None:
        registry = self._register_fake(sample_settings, fake_mcp_tools)
        view = registry.tool_view({"get_tasks_today"})
        assert [
            d.name
            for t in view.to_google_tools()
            for d in t.function_declarations
        ] == ["get_tasks_today", "discover_tools"]
        assert [
            t["function"]["name"] for t in view.to_openai_tools()
        ] == ["get_tasks_today", "discover_tools"]


# ── connect / close ────────────────────────────────────────────────────


class TestLifecycle:
    @pytest.mark.asyncio
    async def test_connect_preserves_venv_symlink(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_mcp_session
    ) -> None:
        """MCP startup must preserve the venv symlink path."""
        real_python = tmp_path / "sys_python3"
        real_python.write_text("#!/bin/sh\n")

        venv_bin = tmp_path / "mcp" / ".venv" / "bin"
        venv_bin.mkdir(parents=True)
        venv_python = venv_bin / "python"
        venv_python.symlink_to(real_python)

        monkeypatch.setenv("GEMINI_API_KEY", "fake")

        catalog_path = tmp_path / "tool_catalog.json"

        settings = Settings(
            _env_file=None,
            mcp_servers_file=tmp_path / "servers.json",
            mcp_tool_catalog_file=catalog_path,
            gemini_api_key="fake",
            piper_model=tmp_path / "fake.onnx",
            mcp_server_venv=venv_python,
            mcp_server_cwd=tmp_path / "mcp",
            mcp_server_src=tmp_path / "mcp" / "src",
        )

        registry = ToolRegistry(settings)

        live_tools = mock_mcp_session.list_tools.return_value.tools
        catalog_path.write_text(
            json.dumps({
                "version": 1,
                "servers": [
                    {
                        "name": "vitaos",
                        "module": registry._server_configs["vitaos"].module,
                        "tools": [
                            {
                                "name": tool.name,
                                "description": tool.description or "",
                                "input_schema": tool.input_schema,
                                "destructive_hint": _is_destructive(tool),
                            }
                            for tool in live_tools
                        ],
                    }
                ],
            }),
            encoding="utf-8",
        )

        captured_params = {}

        @asynccontextmanager
        async def fake_stdio(params):
            captured_params["params"] = params
            yield (MagicMock(), MagicMock())

        @asynccontextmanager
        async def fake_session(read, write):
            yield mock_mcp_session

        with (
            patch(
                "troko_agent.mcp.registry.stdio_client",
                side_effect=fake_stdio,
            ),
            patch(
                "troko_agent.mcp.registry.ClientSession",
                side_effect=fake_session,
            ),
        ):
            tools = await registry.connect()

            try:
                assert len(tools[0].function_declarations) == 8

                # connect() loads the catalog but does not start the server.
                assert captured_params == {}

                await registry._ensure_connected("vitaos")

                assert captured_params["params"].command == os.path.abspath(
                    venv_python
                )
                assert captured_params["params"].command != str(real_python)

                assert captured_params["params"].args == [
                    "-m",
                    "mcp_vitaos.server",
                ]

                assert captured_params["params"].env["PYTHONPATH"] == os.path.abspath(
                    tmp_path / "mcp" / "src"
                )
                assert "GEMINI_API_KEY" not in captured_params["params"].env
                assert "HOME" in captured_params["params"].env
            finally:
                await registry.close()


# ── call_tool & EventBus ───────────────────────────────────────────────


class TestCallTool:
    @pytest.mark.asyncio
    async def test_returns_text_and_emits_tool_events_on_success(self, sample_settings) -> None:
        bus = EventBus()
        events: list[ToolEvent] = []
        bus.subscribe("tool_event", events.append)
        registry = ToolRegistry(sample_settings, event_bus=bus)

        content = MagicMock()
        content.text = '{"path": "01 Inbox/Inbox - Test.md"}'
        result = MagicMock(is_error=False, content=[content])

        session = AsyncMock()
        session.call_tool = AsyncMock(return_value=result)
        _attach(registry, session, "capture_inbox")

        out = await registry.call_tool("capture_inbox", {"title": "Test"})
        assert "01 Inbox" in out
        assert [e.status for e in events] == ["running", "ok"]
        assert events[0].tool == "capture_inbox"

    @pytest.mark.asyncio
    async def test_prefixes_error_and_enriches_obsidian_unreachable(self, sample_settings) -> None:
        bus = EventBus()
        events: list[ToolEvent] = []
        bus.subscribe("tool_event", events.append)
        registry = ToolRegistry(sample_settings, event_bus=bus)

        content = MagicMock()
        content.text = "Connection to Obsidian unreachable"
        result = MagicMock(is_error=True, content=[content])

        session = AsyncMock()
        session.call_tool = AsyncMock(return_value=result)
        _attach(registry, session, "get_tasks_today", server="vitaos")

        out = await registry.call_tool("get_tasks_today", {})
        assert out.startswith("[ERROR]")
        assert "Obsidian unreachable" in out
        assert "open_target" in out
        assert events[-1].status == "error"

    @pytest.mark.asyncio
    async def test_returns_error_when_session_none(self, sample_settings) -> None:
        registry = ToolRegistry(sample_settings)
        out = await registry.call_tool("anything", {})
        assert out.startswith("[ERROR]")


    @pytest.mark.asyncio
    async def test_transport_failure_marks_operation_uncertain_without_retry(self, sample_settings) -> None:
        import sqlite3

        registry = ToolRegistry(sample_settings)
        session = AsyncMock()
        session.call_tool = AsyncMock(side_effect=TimeoutError("response lost"))
        _attach(registry, session, "capture_inbox")

        result = await registry.execute_tool("capture_inbox", {"title": "x"})

        assert result.is_error is True
        assert result.outcome_uncertain is True
        session.call_tool.assert_awaited_once()
        with sqlite3.connect(sample_settings.agent_db_path) as db:
            state = db.execute("SELECT state FROM operations").fetchone()[0]
        assert state == "uncertain"

    @pytest.mark.asyncio
    async def test_returns_error_for_unknown_tool(self, sample_settings) -> None:
        registry = ToolRegistry(sample_settings)
        _attach(registry, AsyncMock(), "capture_inbox")
        out = await registry.call_tool("nonexistent", {})
        assert "[ERROR]" in out and "no registrada" in out.lower()

    @pytest.mark.asyncio
    async def test_execute_tool_denies_unregistered_tool_without_dispatch(self, sample_settings) -> None:
        registry = ToolRegistry(sample_settings)
        dispatch = AsyncMock()
        registry._execute_tool_unjournaled = dispatch

        result = await registry.execute_tool("nonexistent", {"command": "unsafe"})

        assert result.is_error is True
        assert "no registrada" in result.output
        dispatch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_returns_error_on_exception(self, sample_settings) -> None:
        registry = ToolRegistry(sample_settings)
        session = AsyncMock()
        session.call_tool = AsyncMock(
            side_effect=ConnectionRefusedError("Obsidian is closed")
        )
        _attach(registry, session, "capture_inbox")
        out = await registry.call_tool("capture_inbox", {"title": "X"})
        assert "[ERROR]" in out
        assert "Obsidian" in out


# ── multi-server ───────────────────────────────────────────────────────


def _mcp_tool(name: str, annotations: ToolAnnotations | None = None) -> McpTool:
    return McpTool(
        name=name,
        description=f"{name} tool",
        inputSchema={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        annotations=annotations,
    )


@pytest.fixture()
def multi(tmp_path: Path, sample_settings):
    """Build a lazy registry backed by a generated static catalog."""

    def build(
        servers: list[dict],
        tools_by_server: dict[str, list[str]],
        broken=(),
    ):
        entries = [
            {
                "venv": "/x/python",
                "module": "m",
                "cwd": "/x",
                **server,
            }
            for server in servers
        ]

        servers_path = tmp_path / "servers.json"
        servers_path.write_text(
            json.dumps({"servers": entries}),
            encoding="utf-8",
        )

        catalog_servers = []
        for server in entries:
            if not server.get("enabled", True):
                continue

            server_tools = []
            for name in tools_by_server.get(server["name"], []):
                tool = _mcp_tool(name)
                server_tools.append(
                    {
                        "name": tool.name,
                        "description": tool.description or "",
                        "input_schema": tool.input_schema,
                        "destructive_hint": False,
                    }
                )

            catalog_servers.append(
                {
                    "name": server["name"],
                    "module": server["module"],
                    "tools": server_tools,
                }
            )

        catalog_path = tmp_path / "tool_catalog.json"
        catalog_path.write_text(
            json.dumps({"version": 1, "servers": catalog_servers}),
            encoding="utf-8",
        )

        sample_settings.mcp_servers_file = servers_path
        sample_settings.mcp_tool_catalog_file = Path("tool_catalog.json")

        registry = ToolRegistry(sample_settings)
        opened: list[str] = []
        closed: list[str] = []

        async def fake_open(cfg: MCPServerConfig) -> _Connection:
            opened.append(cfg.name)
            if cfg.name in broken:
                raise FileNotFoundError(f"no existe {cfg.venv}")

            stack = AsyncExitStack()
            stack.push_async_callback(_record(closed, cfg.name))
            tools = [
                _mcp_tool(name)
                for name in tools_by_server.get(cfg.name, [])
            ]
            session = AsyncMock()
            return _Connection(cfg, stack, session, tools)

        registry._open = fake_open  # type: ignore[method-assign]
        return registry, opened, closed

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
        registry, opened, _ = multi(
            [{"name": "vitaos"}, {"name": "pc"}],
            {"vitaos": ["capture_inbox"], "pc": ["open_target", "move_file"]},
        )
        tools = await registry.connect()

        assert opened == []
        assert _names(tools) == ["capture_inbox", "open_target", "move_file"]
        assert registry.server_tool_counts == {"vitaos": 1, "pc": 2}
        assert registry.failed_servers == {}

    @pytest.mark.asyncio
    async def test_routes_each_call_to_the_owning_server(self, multi) -> None:
        registry, _, _ = multi(
            [{"name": "vitaos"}, {"name": "pc"}],
            {"vitaos": ["capture_inbox"], "pc": ["open_target"]},
        )
        await registry.connect()
        vitaos = await registry._ensure_connected("vitaos")
        pc = await registry._ensure_connected("pc")

        pc.session.call_tool = AsyncMock(
            return_value=MagicMock(is_error=False, content=[MagicMock(text="pc")])
        )
        vitaos.session.call_tool = AsyncMock(
            return_value=MagicMock(is_error=False, content=[MagicMock(text="vitaos")])
        )

        assert await registry.call_tool("open_target", {"target": "obsidian"}) == "pc"
        assert await registry.call_tool("capture_inbox", {"title": "x"}) == "vitaos"
        pc.session.call_tool.assert_awaited_once_with(
            "open_target", {"target": "obsidian"}
        )

    @pytest.mark.asyncio
    async def test_name_collision_prefixes_only_the_later_server(self, multi) -> None:
        registry, _, _ = multi(
            [{"name": "vitaos"}, {"name": "pc"}],
            {"vitaos": ["search", "capture_inbox"], "pc": ["search", "open_target"]},
        )
        tools = await registry.connect()
        assert _names(tools) == [
            "search", "capture_inbox", "pc__search", "open_target"
        ]

        vitaos = await registry._ensure_connected("vitaos")
        pc = await registry._ensure_connected("pc")
        for conn in (vitaos, pc):
            conn.session.call_tool = AsyncMock(
                return_value=MagicMock(
                    is_error=False,
                    content=[MagicMock(text=conn.config.name)],
                )
            )

        assert await registry.call_tool("search", {}) == "vitaos"
        assert await registry.call_tool("pc__search", {}) == "pc"
        pc.session.call_tool.assert_awaited_once_with("search", {})

    @pytest.mark.asyncio
    async def test_disabled_server_is_never_started_nor_reported(self, multi) -> None:
        registry, opened, _ = multi(
            [{"name": "vitaos"}, {"name": "pc", "enabled": False}],
            {"vitaos": ["capture_inbox"], "pc": ["open_target"]},
        )
        tools = await registry.connect()

        assert opened == []
        assert _names(tools) == ["capture_inbox"]
        assert registry.failed_servers == {}

    @pytest.mark.asyncio
    async def test_failed_server_is_isolated_and_reported(self, multi) -> None:
        registry, opened, _ = multi(
            [{"name": "pc"}, {"name": "vitaos"}],
            {"vitaos": ["capture_inbox"], "pc": ["open_target"]},
            broken={"pc"},
        )
        tools = await registry.connect()

        assert opened == []
        assert _names(tools) == ["open_target", "capture_inbox"]

        failed = await registry.execute_tool("open_target", {})
        assert failed.is_error
        assert "FileNotFoundError" in registry.failed_servers["pc"]

        await registry._ensure_connected("vitaos")
        assert "vitaos" in registry._connections
        assert "pc" not in registry._connections

    @pytest.mark.asyncio
    async def test_tool_execution_error_does_not_mark_server_as_failed(
        self, multi
    ) -> None:
        registry, _, _ = multi(
            [{"name": "pc"}],
            {"pc": ["open_target"]},
        )
        await registry.connect()

        conn = await registry._ensure_connected("pc")
        conn.session.call_tool = AsyncMock(
            side_effect=RuntimeError("fallo puntual de herramienta")
        )

        result = await registry.execute_tool("open_target", {})

        assert result.is_error
        assert "pc" not in registry.failed_servers
        assert "pc" in registry._connections

    @pytest.mark.asyncio
    async def test_broken_servers_fail_on_first_call_without_crashing_connect(
        self, multi
    ) -> None:
        registry, opened, _ = multi(
            [{"name": "vitaos"}, {"name": "pc"}],
            {"vitaos": ["a"], "pc": ["b"]},
            broken={"vitaos", "pc"},
        )
        tools = await registry.connect()

        assert opened == []
        assert _names(tools) == ["a", "b"]

        res_v = await registry.execute_tool("a", {})
        res_p = await registry.execute_tool("b", {})

        assert res_v.is_error
        assert res_p.is_error
        assert "FileNotFoundError" in registry.failed_servers["vitaos"]
        assert "FileNotFoundError" in registry.failed_servers["pc"]

    @pytest.mark.asyncio
    async def test_no_enabled_servers_means_no_tools_and_no_error(self, multi) -> None:
        registry, opened, _ = multi(
            [{"name": "pc", "enabled": False}],
            {},
        )
        assert await registry.connect() == []
        assert opened == []

    @pytest.mark.asyncio
    async def test_connecting_twice_reconnects_instead_of_duplicating_servers(
        self, multi
    ) -> None:
        registry, opened, closed = multi(
            [{"name": "vitaos"}, {"name": "pc"}],
            {"vitaos": ["a"], "pc": ["b"]},
        )
        await registry.connect()
        await registry._ensure_connected("vitaos")
        await registry._ensure_connected("pc")

        tools = await registry.connect()

        assert closed == ["pc", "vitaos"]
        assert opened == ["vitaos", "pc"]
        assert registry._connections == {}
        assert _names(tools) == ["a", "b"]

    @pytest.mark.asyncio
    async def test_close_shuts_servers_down_in_reverse_order(self, multi) -> None:
        registry, _, closed = multi(
            [{"name": "vitaos"}, {"name": "pc"}, {"name": "memory"}],
            {"vitaos": ["a"], "pc": ["b"], "memory": ["c"]},
        )
        await registry.connect()
        await registry._ensure_connected("vitaos")
        await registry._ensure_connected("pc")
        await registry._ensure_connected("memory")

        await registry.close()

        assert closed == ["memory", "pc", "vitaos"]
        assert registry._connections == {}
        assert registry.specs

    @pytest.mark.asyncio
    async def test_close_keeps_going_if_one_server_fails_to_close(self, multi) -> None:
        registry, _, closed = multi(
            [{"name": "vitaos"}, {"name": "pc"}],
            {"vitaos": ["a"], "pc": ["b"]},
        )
        await registry.connect()
        await registry._ensure_connected("vitaos")
        await registry._ensure_connected("pc")

        async def boom() -> None:
            raise RuntimeError("no cierra")

        registry._connections["pc"].stack.push_async_callback(boom)
        await registry.close()

        assert closed == ["pc", "vitaos"]

    @pytest.mark.asyncio
    async def test_concurrent_calls_to_same_server_open_only_one_connection(self, multi) -> None:
        registry, opened, _ = multi([{"name": "vitaos"}], {"vitaos": ["capture_inbox", "list_inbox"]})
        await registry.connect()

        gate = asyncio.Event()
        base_open = registry._open
        session = AsyncMock()
        session.call_tool = AsyncMock(return_value=MagicMock(is_error=False, content=[MagicMock(text="ok")]))

        async def slow_open(cfg: MCPServerConfig) -> _Connection:
            conn = await base_open(cfg)
            await gate.wait()
            conn.session = session
            return conn

        registry._open = slow_open  # type: ignore[method-assign]
        t1 = asyncio.create_task(registry.execute_tool("capture_inbox", {"title": "a"}))
        t2 = asyncio.create_task(registry.execute_tool("list_inbox", {}))
        await asyncio.sleep(0)
        gate.set()

        r1, r2 = await asyncio.gather(t1, t2)
        assert not r1.is_error and not r2.is_error
        assert opened == ["vitaos"]
        assert len(registry._connections) == 1
        assert session.call_tool.await_count == 2

    @pytest.mark.asyncio
    async def test_live_metadata_mismatch_closes_connection_without_partial_state(self, multi) -> None:
        registry, opened, closed = multi([{"name": "vitaos"}], {"vitaos": ["capture_inbox", "list_inbox"]})
        await registry.connect()

        base_open = registry._open

        async def mismatched_open(cfg: MCPServerConfig) -> _Connection:
            conn = await base_open(cfg)
            conn.tools = [
                _mcp_tool("capture_inbox"),
                _mcp_tool("list_inbox", ToolAnnotations(destructive_hint=True)),
            ]
            return conn

        registry._open = mismatched_open  # type: ignore[method-assign]
        res = await registry.execute_tool("capture_inbox", {"title": "x"})
        assert res.is_error
        assert "destructiveHint" in res.output
        assert opened == ["vitaos"]
        assert closed == ["vitaos"]
        assert "vitaos" not in registry._connections
        assert "vitaos" in registry.failed_servers

    def test_bad_servers_json_fails_at_construction(
        self, tmp_path: Path, sample_settings
    ) -> None:
        bad = tmp_path / "servers.json"
        bad.write_text("{ no es json")
        sample_settings.mcp_servers_file = bad

        with pytest.raises(ConfigError):
            ToolRegistry(sample_settings)


# ── confirmation flag (MCP destructiveHint) ───────────────────────────


class TestRequiresConfirmation:
    @staticmethod
    def _registry(
        sample_settings, *tools: McpTool, server: str = "pc"
    ) -> ToolRegistry:
        registry = ToolRegistry(sample_settings)
        cfg = MCPServerConfig(name=server, venv="/x/python", module="m", cwd="/x")
        registry._register(
            _Connection(cfg, AsyncExitStack(), AsyncMock(), list(tools))
        )
        return registry

    def test_only_tools_the_server_explicitly_marked_destructive_need_confirmation(
        self, sample_settings
    ) -> None:
        registry = self._registry(
            sample_settings,
            _mcp_tool("trash_file", ToolAnnotations(destructive_hint=True)),
            _mcp_tool("list_dir"),
            _mcp_tool("find_files", ToolAnnotations(read_only_hint=True)),
            _mcp_tool("odd", ToolAnnotations(destructive_hint=False)),
        )

        assert registry.requires_confirmation("trash_file") is True
        for name in ("list_dir", "find_files", "odd", "inexistente"):
            assert registry.requires_confirmation(name) is False

    def test_untyped_tool_objects_never_trigger_confirmation(self, sample_settings) -> None:
        loose = SimpleNamespace(
            name="x", description="d", input_schema=None, annotations=MagicMock()
        )
        registry = self._registry(sample_settings, loose)

        assert not registry._confirm

    def test_the_flag_follows_the_exposed_name_when_a_collision_adds_a_prefix(
        self, sample_settings
    ) -> None:
        registry = ToolRegistry(sample_settings)
        for server, tool in (
            ("vitaos", _mcp_tool("delete", None)),
            ("pc", _mcp_tool("delete", ToolAnnotations(destructive_hint=True))),
        ):
            cfg = MCPServerConfig(name=server, venv="/x/python", module="m", cwd="/x")
            registry._register(
                _Connection(cfg, AsyncExitStack(), AsyncMock(), [tool])
            )

        assert registry.requires_confirmation("delete") is False
        assert registry.requires_confirmation("pc__delete") is True

    @pytest.mark.asyncio
    async def test_close_preserves_confirmation_flags(self, sample_settings) -> None:
        registry = self._registry(
            sample_settings,
            _mcp_tool("trash_file", ToolAnnotations(destructive_hint=True)),
        )

        await registry.close()

        assert registry.requires_confirmation("trash_file") is True


class TestNormalizeFunctionsPrefix:
    def test_normalize_tool_name_strips_functions_prefix_only(self) -> None:
        assert normalize_tool_name("functions/find_files") == "find_files"
        assert normalize_tool_name("  functions/move_file  ") == "move_file"
        assert normalize_tool_name("functions/pc__search") == "pc__search"
        assert normalize_tool_name("find_files") == "find_files"

    @pytest.mark.asyncio
    async def test_call_tool_and_metadata_normalize_functions_prefix(
        self, sample_settings
    ) -> None:
        bus = EventBus()
        events: list[ToolEvent] = []
        bus.subscribe("tool_event", events.append)
        registry = ToolRegistry(sample_settings, event_bus=bus)

        cfg = MCPServerConfig(name="pc", venv="/x/python", module="m", cwd="/x")
        session = AsyncMock()
        session.call_tool = AsyncMock(
            return_value=MagicMock(
                is_error=False,
                content=[MagicMock(text='{"ok": true, "matches": []}')],
            )
        )
        conn = _Connection(
            cfg,
            AsyncExitStack(),
            session,
            [
                _mcp_tool("find_files", ToolAnnotations(read_only_hint=True)),
                _mcp_tool("move_file", ToolAnnotations(destructive_hint=True)),
            ],
        )
        registry._connections["pc"] = conn
        registry._register(conn)

        assert registry.requires_confirmation("functions/move_file") is True
        assert registry.server_for("functions/find_files") == "pc"

        out = await registry.call_tool(
            "functions/find_files",
            {"query": "E.A.E.P", "root": "~/Documentos/VitaOS"},
        )
        assert '"ok": true' in out
        session.call_tool.assert_awaited_once_with(
            "find_files",
            {"query": "E.A.E.P", "root": "~/Documentos/VitaOS"},
        )
        assert [e.tool for e in events] == ["find_files", "find_files"]
        assert [e.status for e in events] == ["running", "ok"]

        err = await registry.call_tool("functions/inexistente", {})
        assert "[ERROR]" in err and "no registrada" in err.lower()
