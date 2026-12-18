"""End-to-end regression tests for all 6 production bugs against real MCP wiring."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from google.genai import types
from troko_agent.agent import TrokoAgent
from troko_agent.config import Settings
from troko_agent.core.events import AgentState, EventBus
from troko_agent.mcp.registry import ToolRegistry

from tests.conftest import make_gemini_response


class TestRegression1RealMCPDiscoveryAndMarkdownReading:
    @pytest.mark.asyncio
    async def test_shipped_servers_json_discovers_all_vitaos_and_pc_tools(self) -> None:
        """Bug #1: Real stdio connections validate all 10 VitaOS + 14 PC tools."""
        shipped_servers = Path(__file__).resolve().parents[1] / "servers.json"
        settings = Settings(
            _env_file=None,
            gemini_api_key="test-key",
            mcp_servers_file=shipped_servers,
        )
        registry = ToolRegistry(settings, event_bus=EventBus())
        google_tools = await registry.connect()
        try:
            assert registry.failed_servers == {}
            # Validate both real MCP servers against the static catalog.
            await registry._ensure_connected("vitaos")
            await registry._ensure_connected("pc")
            assert set(registry._connections) == {"vitaos", "pc"}
            assert registry.failed_servers == {}
            assert registry.server_tool_counts == {"vitaos": 13, "pc": 20}
            assert registry.requires_confirmation("confirm_study_record")
            assert registry.requires_confirmation("discard_study_record")
            assert registry.requires_confirmation("apply_academic_migration")
            names = set(registry.specs)
            for required in (
                "list_vault",
                "read_note",
                "list_projects",
                "list_study_records",
                "create_inbox_report",
                "list_dir",
                "read_text_file",
                "move_file",
                "window_control",
                "propose_organize",
                "apply_organize",
                "propose_academic_migration",
                "apply_academic_migration",
                "open_target",
            ):
                assert required in names

            # Verify both provider tool exports stay in sync & Groq schemas are compact.
            google_names = {d.name for d in google_tools[0].function_declarations}
            openai_tools = registry.to_openai_tools(compact=True)
            openai_names = {t["function"]["name"] for t in openai_tools}
            assert google_names == openai_names == names
            assert len(json.dumps(openai_tools, ensure_ascii=False)) < 10500
            dynamic_view = registry.tool_view(
                {"list_dir", "find_files", "read_text_file", "propose_academic_migration"}
            )
            assert len(json.dumps(dynamic_view.to_openai_tools(compact=True), ensure_ascii=False)) < 3500
        finally:
            await registry.close()


class TestRegression2SemanticVitaOSOrganization:
    @pytest.mark.asyncio
    async def test_semantic_vitaos_workflow_reads_rules_and_moves_to_05_references(
        self, tmp_path: Path, sample_settings: Settings
    ) -> None:
        """Bug #1 + #2 + #6: Inspect vault tree -> read .md rules -> move PDFs to 05 References."""
        vault = tmp_path / "home" / "Documentos" / "VitaOS"
        (vault / ".obsidian").mkdir(parents=True)
        (vault / "00 System").mkdir()
        (vault / "05 References").mkdir()
        (vault / "00 System" / "Architecture.md").write_text(
            "# Architecture\nPDFs sueltos van en 05 References.", encoding="utf-8"
        )
        (vault / "00 System" / "VitaOS.md").write_text("# VitaOS\nBóveda personal.", encoding="utf-8")
        (vault / "00 System" / "VitaOS Config.md").write_text(
            "---\ncurrent_period: C1\n---\n", encoding="utf-8"
        )
        (vault / "E.T.pdf").write_bytes(b"%PDF-1.4")

        # Isolated mcp-pc-control server pointing only to tmp_path/home.
        pc_root = Path(__file__).resolve().parents[2] / "mcp-pc-control"
        policy_file = tmp_path / "pc-control.json"
        policy_file.write_text(
            json.dumps(
                {
                    "paths": {
                        "allowed_roots": ["~"],
                        "blocked_paths": ["**/.obsidian", "**/.env"],
                        "organize_roots": ["~"],
                        "write_roots": ["~"],
                    }
                }
            ),
            encoding="utf-8",
        )
        servers_file = tmp_path / "servers.json"
        servers_file.write_text(
            json.dumps(
                {
                    "servers": [
                        {
                            "name": "pc",
                            "venv": str(pc_root / ".venv" / "bin" / "python"),
                            "module": "mcp_pc_control.server",
                            "cwd": str(pc_root),
                            "src": str(pc_root / "src"),
                            "env": {
                                "PC_HOME": str(tmp_path / "home"),
                                "PC_CONTROL_CONFIG": str(policy_file),
                                "PC_STAGING_DIR": str(tmp_path / "staging"),
                                "PC_HISTORY_DIR": str(tmp_path / "history"),
                                "PC_TRASH_DIR": str(tmp_path / "trash"),
                            },
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        # Build an isolated catalog using the generated PC metadata.
        source_catalog = Path(__file__).resolve().parents[1] / "tool_catalog.json"
        source_data = json.loads(source_catalog.read_text(encoding="utf-8"))
        pc_catalog = next(
            server
            for server in source_data["servers"]
            if server["name"] == "pc"
        )
        catalog_file = tmp_path / "tool_catalog.json"
        catalog_file.write_text(
            json.dumps(
                {
                    "version": source_data["version"],
                    "servers": [pc_catalog],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        sample_settings.mcp_servers_file = servers_file
        sample_settings.mcp_tool_catalog_file = catalog_file
        sample_settings.llm_cascade = ["google:gemini-3.5-flash-lite"]

        bus = EventBus()
        registry = ToolRegistry(sample_settings, event_bus=bus)
        with patch("troko_agent.llm.cascade.genai.Client") as mock_client_cls:
            client = MagicMock()
            mock_client_cls.return_value = client
            client.models.generate_content.side_effect = [
                make_gemini_response(
                    function_calls=[("list_dir", {"path": "~/Documentos/VitaOS", "depth": 2})]
                ),
                make_gemini_response(
                    function_calls=[
                        ("read_text_file", {"path": "~/Documentos/VitaOS/00 System/Architecture.md"}),
                        ("read_text_file", {"path": "~/Documentos/VitaOS/00 System/VitaOS.md"}),
                        (
                            "read_text_file",
                            {"path": "~/Documentos/VitaOS/00 System/VitaOS Config.md"},
                        ),
                    ]
                ),
                make_gemini_response(
                    function_calls=[
                        (
                            "move_file",
                            {
                                "src": "~/Documentos/VitaOS/E.T.pdf",
                                "dst": "~/Documentos/VitaOS/05 References/",
                            },
                        )
                    ]
                ),
                make_gemini_response(
                    text="Leí tus notas del sistema y propongo mover E.T.pdf a 05 References. ¿Lo confirmo?"
                ),
            ]

            agent = TrokoAgent(sample_settings, registry, event_bus=bus)
            await agent.initialize()
            try:
                # propose_organize refuses blind extension sorting inside VitaOS vault.
                blind_res = json.loads(
                    await registry.call_tool("propose_organize", {"path": "~/Documentos/VitaOS"})
                )
                assert blind_res["ok"] is False
                assert "move_file" in blind_res["error"]

                # Semantic multi-step flow holds move_file in AWAITING_CONFIRMATION.
                r1 = await agent.process_turn(
                    "Lee Architecture.md, VitaOS.md y VitaOS Config.md y organiza VitaOS"
                )
                assert "05 References" in r1
                assert agent.state == AgentState.AWAITING_CONFIRMATION
                assert (vault / "E.T.pdf").exists()

                # Bug #3: Whisper typo "Si aplcar" executes move_file deterministically!
                r2 = await agent.process_turn("Si aplcar")
                assert "Moví" in r2
                assert not (vault / "E.T.pdf").exists()
                assert (vault / "05 References" / "E.T.pdf").exists()
            finally:
                await agent.shutdown()


class TestRegression4GroqTpmToGeminiFallback:
    @pytest.mark.asyncio
    async def test_groq_tool_call_then_429_tpm_falls_back_to_gemini_without_400(
        self, sample_settings: Settings
    ) -> None:
        """Bug #4: Canonical history translates cleanly from Groq tool calls to Google GenAI."""
        sample_settings.groq_api_key = "gsk_test"
        sample_settings.llm_cascade = ["groq:openai/gpt-oss-120b", "google:gemini-3.5-flash-lite"]

        bridge = AsyncMock()
        bridge.connect = AsyncMock(
            return_value=[
                types.Tool(
                    function_declarations=[
                        types.FunctionDeclaration(name="read_note", description="Read note")
                    ]
                )
            ]
        )
        bridge.close = AsyncMock()
        bridge.requires_confirmation = MagicMock(return_value=False)
        bridge.server_for = MagicMock(return_value="vitaos")
        bridge.call_tool = AsyncMock(return_value='{"path": "00 System/VitaOS.md", "content": "OK"}')

        def groq_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            if any(m["role"] == "tool" for m in body["messages"]):
                return httpx.Response(
                    429,
                    json={"error": {"message": "Rate limit reached for tokens per minute (TPM)"}},
                )
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "tool_calls": [
                                    {
                                        "id": "call_groq_1",
                                        "type": "function",
                                        "function": {
                                            "name": "read_note",
                                            "arguments": '{"path": "VitaOS.md"}',
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )

        captured_contents = []

        def google_generate(*, model: str, contents, config):
            captured_contents.append(contents)
            return make_gemini_response(text="Leí VitaOS.md correctamente.")

        with patch("troko_agent.llm.cascade.genai.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client.models.generate_content.side_effect = google_generate
            mock_client_cls.return_value = mock_client

            agent = TrokoAgent(sample_settings, bridge)
            await agent.initialize()
            await agent._cascade._http.aclose()
            agent._cascade._http = httpx.AsyncClient(
                base_url=sample_settings.groq_base_url,
                transport=httpx.MockTransport(groq_handler),
            )
            try:
                reply = await agent.process_turn("Lee VitaOS.md")
            finally:
                await agent.shutdown()

        assert reply == "Leí VitaOS.md correctamente."
        assert len(captured_contents) == 1
        sent = captured_contents[0]
        assert [c.role for c in sent] == ["user"]
        assert any("read_note" in p.text for p in sent[0].parts if p.text)
