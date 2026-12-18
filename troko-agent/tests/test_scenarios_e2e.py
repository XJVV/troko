"""Functional & integration scenarios A-I across Agent, LLM cascade, MCP stdio, Security & Journal."""

from __future__ import annotations

import asyncio
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from google.genai import errors as genai_errors
from troko_agent.agent import TrokoAgent
from troko_agent.config import Settings
from troko_agent.core.events import AgentState, ErrorEvent, EventBus
from troko_agent.core.state_machine import PendingToolCall
from troko_agent.llm.canonical_history import CanonicalHistory
from troko_agent.llm.cascade import LLMCascade, ProviderCallError
from troko_agent.mcp.contracts import validate_and_normalize_arguments
from troko_agent.mcp.registry import ToolRegistry
from troko_agent.operations import OperationState, SQLiteOperationJournal
from troko_agent.security.confirmation import ConfirmationEngine, ConfirmationError

from tests.conftest import make_gemini_response


def _setup_sandboxed_pc_registry(
    tmp_path: Path, sample_settings: Settings, *, strict_production_security: bool = True
) -> tuple[ToolRegistry, Path]:
    """Create an isolated MCP PC server + VitaOS temp vault without touching user data."""
    home = tmp_path / "home"
    docs = home / "Documentos"
    downloads = home / "Descargas"
    vitaos = docs / "VitaOS"
    for rel in (
        "00 System",
        "01 Inbox",
        "03 Projects/12 IoT Developer",
        "04 Estudios/Ingeniería en Sistemas Computacionales/C1/Álgebra Superior",
        "04 Estudios/Cursos/Curso de Python",
        "05 References",
    ):
        (vitaos / rel).mkdir(parents=True, exist_ok=True)
    downloads.mkdir(parents=True, exist_ok=True)

    pc_root = Path(__file__).resolve().parents[2] / "mcp-pc-control"
    agent_root = Path(__file__).resolve().parents[1]

    policy_file = tmp_path / "pc-control.json"
    policy_file.write_text(
        json.dumps(
            {
                "paths": {
                    "allowed_roots": ["~"],
                    "blocked_paths": ["**/.obsidian", "**/.env"],
                    "organize_roots": ["~/Descargas", "~/Documentos"],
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
                            "PC_HOME": str(home),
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

    source_catalog = json.loads((agent_root / "tool_catalog.json").read_text(encoding="utf-8"))
    pc_catalog = next(s for s in source_catalog["servers"] if s["name"] == "pc")
    catalog_file = tmp_path / "tool_catalog.json"
    catalog_file.write_text(
        json.dumps({"version": source_catalog["version"], "servers": [pc_catalog]}, ensure_ascii=False),
        encoding="utf-8",
    )

    if strict_production_security:
        (tmp_path / "security.json").write_text(
            (agent_root / "security.json").read_text(encoding="utf-8"), encoding="utf-8"
        )
        (tmp_path / "policies.json").write_text(
            (agent_root / "policies.json").read_text(encoding="utf-8"), encoding="utf-8"
        )

    sample_settings.mcp_servers_file = servers_file
    sample_settings.mcp_tool_catalog_file = catalog_file
    bus = EventBus()
    return ToolRegistry(sample_settings, event_bus=bus), home


def _make_docx(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", xml)


def _make_pptx(path: Path, slide_text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        f"<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>{slide_text}</a:t></a:r>"
        "</a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("ppt/slides/slide1.xml", xml)


class TestScenarioAAndBConversationAndRouting:
    @pytest.mark.asyncio
    async def test_scenario_a_plain_conversation_without_tools(self, sample_settings) -> None:
        mock_bridge = AsyncMock()
        mock_bridge.connect = AsyncMock(return_value=[])
        mock_bridge.close = AsyncMock()
        sample_settings.llm_cascade = ["google:gemini-3.8-flash"]
        agent = TrokoAgent(sample_settings, mock_bridge, event_bus=EventBus())
        agent._cascade._client = MagicMock()
        agent._initialized = True
        agent._cascade._client.models.generate_content.return_value = make_gemini_response(
            text="Todo bien Julio, listo para ayudarte."
        )
        reply = await agent.process_turn("Hola, ¿cómo estás?")
        assert "listo" in reply.lower()
        mock_bridge.call_tool.assert_not_called()

    @pytest.mark.asyncio
    async def test_scenario_b_spanish_file_routing_and_groq_contract_recovery(
        self, tmp_path: Path, sample_settings: Settings
    ) -> None:
        registry, home = _setup_sandboxed_pc_registry(tmp_path, sample_settings)
        (home / "Descargas" / "guia_clase.txt").write_text("Apuntes", encoding="utf-8")
        sample_settings.groq_api_key = "gsk_test_key_0123456789"
        sample_settings.llm_cascade = ["groq:llama-3.3-70b-versatile"]

        bus = EventBus()
        agent = TrokoAgent(sample_settings, registry, event_bus=bus)
        try:
            with patch("troko_agent.llm.cascade.httpx.AsyncClient") as fake_http:
                await agent.initialize()
                # CapabilityRegistry exposes list_dir & find_files naturally for Spanish phrasing
                hits = {s.exposed_name for s in registry.search_tools("busca archivos en descargas", limit=8)}
                assert {"find_files", "list_dir"} & hits

                # Even if Groq fails once with "attempted to call tool 'find_files' which was not in request.tools",
                # the cascade must classify it as a contract error (NOT cooldown/unavailable) and recover via retry.
                post_mock = AsyncMock(
                    side_effect=[
                        MagicMock(
                            status_code=400,
                            text='{"error":{"code":"tool_use_failed","message":"attempted to call tool \'find_files\' which was not in request.tools"}}',
                            headers={},
                            json=lambda: {
                                "error": {
                                    "code": "tool_use_failed",
                                    "message": "attempted to call tool 'find_files' which was not in request.tools",
                                }
                            },
                        ),
                        MagicMock(
                            status_code=200,
                            headers={},
                            json=lambda: {
                                "choices": [
                                    {
                                        "message": {
                                            "role": "assistant",
                                            "content": None,
                                            "tool_calls": [
                                                {
                                                    "id": "call-1",
                                                    "type": "function",
                                                    "function": {
                                                        "name": "list_dir",
                                                        "arguments": json.dumps({"path": "~/Descargas", "depth": 1}),
                                                    },
                                                }
                                            ],
                                        }
                                    }
                                ]
                            },
                        ),
                        MagicMock(
                            status_code=200,
                            headers={},
                            json=lambda: {
                                "choices": [
                                    {
                                        "message": {
                                            "role": "assistant",
                                            "content": "Encontré guia_clase.txt en Descargas.",
                                        }
                                    }
                                ]
                            },
                        ),
                    ]
                )
                fake_http.return_value = MagicMock(post=post_mock, aclose=AsyncMock())
                agent._cascade._http = fake_http.return_value

                reply = await agent.process_turn("Lista los archivos en Descargas")
                assert "guia_clase.txt" in reply
                assert "groq:llama-3.3-70b-versatile" not in agent._cascade._cooldown_until
        finally:
            await agent.shutdown()


class TestScenarioCAndDMCPMoveAndAcademicMigration:
    @pytest.mark.asyncio
    async def test_scenario_c_move_file_legacy_args_normalized_confirmed_and_replayed(
        self, tmp_path: Path, sample_settings: Settings
    ) -> None:
        registry, home = _setup_sandboxed_pc_registry(tmp_path, sample_settings)
        (home / "Descargas" / "tarea.pdf").write_bytes(b"%PDF-1.4\ndatos")
        sample_settings.llm_cascade = ["google:gemini-3.5-flash-lite"]
        agent = TrokoAgent(sample_settings, registry, event_bus=EventBus())

        with patch("troko_agent.llm.cascade.genai.Client") as mock_client_cls:
            client = MagicMock()
            mock_client_cls.return_value = client
            client.models.generate_content.side_effect = [
                make_gemini_response(
                    function_calls=[
                        (
                            "move_file",
                            {
                                "source_path": "~/Descargas/tarea.pdf",
                                "destination_path": "~/Documentos/VitaOS/05 References/tarea.pdf",
                            },
                        )
                    ]
                ),
                make_gemini_response(text="¿Confirmo mover tarea.pdf a 05 References?"),
                make_gemini_response(text="Listo, moví tarea.pdf."),
            ]
            await agent.initialize()
            try:
                ask = await agent.process_turn("Mueve tarea.pdf a referencias de VitaOS")
                assert "confirmo" in ask.lower()
                assert agent.state == AgentState.AWAITING_CONFIRMATION
                assert agent.state_machine.pending is not None
                # Arguments MUST already be normalized to canonical src/dst before confirmation/journal
                staged_call = agent.state_machine.pending.calls[0]
                assert staged_call.args == {
                    "src": "~/Descargas/tarea.pdf",
                    "dst": "~/Documentos/VitaOS/05 References/tarea.pdf",
                }

                # Confirm and verify file actually moved across stdio MCP
                done = await agent.process_turn("sí, confirma")
                assert "moví" in done.lower()
                assert not (home / "Descargas" / "tarea.pdf").exists()
                assert (home / "Documentos/VitaOS/05 References/tarea.pdf").read_bytes() == b"%PDF-1.4\ndatos"
            finally:
                await agent.shutdown()

    @pytest.mark.asyncio
    async def test_scenario_d_academic_migration_e2e_through_agent_and_report(
        self, tmp_path: Path, sample_settings: Settings
    ) -> None:
        registry, home = _setup_sandboxed_pc_registry(tmp_path, sample_settings)
        _make_docx(home / "Documentos" / "Taller_Algebra_Superior.docx", "Álgebra Superior Matrices")
        _make_pptx(home / "Descargas" / "IoT_MQTT.pptx", "IoT Developer ESP32")
        (home / "Descargas" / "script_ambiguous.py").write_text("print('hola')\n", encoding="utf-8")

        sample_settings.llm_cascade = ["google:gemini-3.5-flash-lite"]
        agent = TrokoAgent(sample_settings, registry, event_bus=EventBus())

        with patch("troko_agent.llm.cascade.genai.Client") as mock_client_cls:
            client = MagicMock()
            mock_client_cls.return_value = client
            await agent.initialize()
            try:
                # 1) Propose + Update in turn 1 -> hold apply_academic_migration for confirmation
                # Build exact responses dynamically using a side_effect helper reading staging plan_id? No, pass via real tool calls!
                client.models.generate_content.side_effect = [
                    make_gemini_response(
                        function_calls=[
                            (
                                "propose_academic_migration",
                                {
                                    "sources": ["~/Documentos", "~/Descargas"],
                                    "vitaos_path": "~/Documentos/VitaOS",
                                },
                            )
                        ]
                    ),
                    make_gemini_response(
                        text="Clasifiqué Taller_Algebra_Superior y IoT_MQTT; script_ambiguous.py es ambiguo. ¿A qué carpeta lo mando?"
                    ),
                ]
                reply1 = await agent.process_turn(
                    "Revisa Documentos y Descargas, clasifica mis archivos académicos y mígralos a VitaOS"
                )
                assert "ambiguo" in reply1.lower() or "carpeta" in reply1.lower()
                # Inspect staged plan created by real MCP server inside tmp_path/staging
                staged_files = list((tmp_path / "staging" / "academic").glob("*.json"))
                assert len(staged_files) == 1
                plan_id = staged_files[0].stem

                # 2) User clarifies Python goes to Curso de Python, agent updates + proposes apply
                client.models.generate_content.side_effect = [
                    make_gemini_response(
                        function_calls=[
                            (
                                "update_academic_migration",
                                {
                                    "plan_id": plan_id,
                                    "updates": [
                                        {
                                            "filename": "script_ambiguous.py",
                                            "destination": "04 Estudios/Cursos/Curso de Python",
                                        }
                                    ],
                                },
                            ),
                            ("apply_academic_migration", {"plan_id": plan_id}),
                        ]
                    ),
                    make_gemini_response(text="Actualicé Python al Curso de Python. ¿Aplico la migración?"),
                    make_gemini_response(text="Migración académica ejecutada con informe en Inbox."),
                ]
                reply2 = await agent.process_turn("Pon script_ambiguous.py en Curso de Python y aplica todo")
                assert "aplico" in reply2.lower()
                assert agent.state == AgentState.AWAITING_CONFIRMATION

                reply3 = await agent.process_turn("sí")
                assert "informe" in reply3.lower()
                assert (home / "Documentos/VitaOS/04 Estudios/Cursos/Curso de Python/script_ambiguous.py").is_file()
                inbox_reports = list((home / "Documentos/VitaOS/01 Inbox").glob("Inbox - Migración académica*.md"))
                assert len(inbox_reports) == 1
                assert "Resumen cuantitativo" in inbox_reports[0].read_text(encoding="utf-8")
            finally:
                await agent.shutdown()


class TestScenarioEPartialCorrections:
    @pytest.mark.asyncio
    async def test_scenario_e_partial_correction_keeps_unaffected_operations(
        self, sample_settings: Settings
    ) -> None:
        class _StagingBridge:
            def __init__(self) -> None:
                self.seq = 0
                self.cancelled: list[tuple[str, str]] = []
                self.attached: list[tuple[str, str]] = []

            async def connect(self):
                return []

            async def close(self):
                return None

            async def call_tool(self, name: str, arguments: dict) -> str:
                return json.dumps({"ok": True, "tool": name, "args": arguments})

            def requires_confirmation(self, name: str, arguments: dict | None = None) -> bool:
                return name == "move_file"

            def server_for(self, name: str) -> str:
                return "pc"

            def stage_operation(self, name: str, arguments: dict) -> str:
                self.seq += 1
                return f"op-{self.seq}"

            def cancel_operation(self, operation_id: str, *, reason: str = "cancelled") -> None:
                self.cancelled.append((operation_id, reason))

            def attach_confirmation(self, operation_id: str, confirmation_id: str) -> None:
                self.attached.append((operation_id, confirmation_id))

        bridge = _StagingBridge()
        sample_settings.llm_cascade = ["google:gemini-3.8-flash"]
        agent = TrokoAgent(sample_settings, bridge, event_bus=EventBus())
        agent._cascade._client = MagicMock()
        agent._initialized = True

        # Turn 1 stages two moves: doc.docx -> Algebra (op-1), script.py -> Ing Sistemas (op-2)
        agent._cascade._client.models.generate_content.side_effect = [
            make_gemini_response(
                function_calls=[
                    ("move_file", {"src": "~/Descargas/doc.docx", "dst": "~/VitaOS/Algebra/doc.docx"}),
                    ("move_file", {"src": "~/Descargas/script.py", "dst": "~/VitaOS/IngSistemas/script.py"}),
                ]
            ),
            make_gemini_response(text="¿Confirmo mover doc.docx y script.py?"),
        ]
        await agent.process_turn("Mueve doc.docx y script.py")
        assert agent.state == AgentState.AWAITING_CONFIRMATION
        assert len(agent.state_machine.pending.calls) == 2

        # Turn 2: User corrects ONLY Python destination; agent updates script.py without wiping doc.docx!
        agent._cascade._client.models.generate_content.side_effect = [
            make_gemini_response(
                function_calls=[
                    (
                        "move_file",
                        {"src": "~/Descargas/script.py", "dst": "~/VitaOS/CursoPython/script.py"},
                    )
                ]
            ),
            make_gemini_response(text="Actualicé Python a CursoPython manteniendo doc.docx. ¿Confirmo ambos?"),
        ]
        reply2 = await agent.process_turn("No, Python va en CursoPython")
        assert "actualicé" in reply2.lower()
        assert agent.state == AgentState.AWAITING_CONFIRMATION
        pending = agent.state_machine.pending
        assert len(pending.calls) == 2
        dsts = {c.args["src"]: c.args["dst"] for c in pending.calls}
        assert dsts["~/Descargas/doc.docx"] == "~/VitaOS/Algebra/doc.docx"
        assert dsts["~/Descargas/script.py"] == "~/VitaOS/CursoPython/script.py"
        # Old staged op-2 (IngSistemas) was cancelled without cancelling op-1 (Algebra)!
        assert ("op-2", "user_modified") in bridge.cancelled
        assert all(op_id != "op-1" for op_id, _ in bridge.cancelled)


class TestScenarioFAndGSecurityAndRecovery:
    @pytest.mark.asyncio
    async def test_scenario_f_security_grants_injection_and_unknown_tools(
        self, tmp_path: Path, sample_settings: Settings
    ) -> None:
        engine = ConfirmationEngine(ttl_seconds=0.05)
        args = {"src": "~/a", "dst": "~/b"}
        grant = engine.issue("op-1", args)

        # Altered arguments fail verification without consuming original grant? Note digest check fails
        with pytest.raises(ConfirmationError, match="does not match"):
            engine.consume(grant.confirmation_id, "op-1", {"src": "~/a", "dst": "~/EVIL"})

        # Exact operation + arguments succeed once, then replay is blocked
        consumed = engine.consume(grant.confirmation_id, "op-1", args)
        assert consumed.consumed is True
        with pytest.raises(ConfirmationError, match="does not exist"):
            engine.consume(grant.confirmation_id, "op-1", args)

        # Expired confirmation grant is rejected
        grant2 = engine.issue("op-2", args)
        await asyncio.sleep(0.08)
        with pytest.raises(ConfirmationError, match="expired"):
            engine.consume(grant2.confirmation_id, "op-2", args)

        # Prompt injection wrapping + CapabilityRegistry unknown/unauthorized filtering
        registry, _ = _setup_sandboxed_pc_registry(
            tmp_path, sample_settings, strict_production_security=True
        )
        await registry.connect()
        try:
            assert registry.is_authorized("unknown_evil_tool") is False
            bad_res = await registry.call_tool("move_file", {"src": "/etc/passwd", "dst": "~/x"})
            assert any(
                tok in bad_res.lower()
                for tok in ("blocked", "permit", "confirm", "no permit", "error")
            )
            spec = registry.specs["read_text_file"]
            _, arg_err = validate_and_normalize_arguments(spec, {"unknown_arg": 1})
            assert arg_err is not None
        finally:
            await registry.close()

    @pytest.mark.asyncio
    async def test_scenario_g_journal_recovery_marks_running_uncertain_without_duplicates(
        self, tmp_path: Path, sample_settings: Settings
    ) -> None:
        db = tmp_path / "journal.sqlite3"
        journal = SQLiteOperationJournal(db)
        running = journal.create(
            server="pc",
            tool="move_file",
            arguments={"src": "~/a", "dst": "~/b"},
            idempotency_key="idem-1",
        )
        journal.transition(running.operation_id, OperationState.AUTHORIZED)
        journal.transition(running.operation_id, OperationState.READY)
        journal.transition(running.operation_id, OperationState.RUNNING)

        pending = journal.create(
            server="pc",
            tool="trash_file",
            arguments={"path": "~/c"},
            idempotency_key="idem-2",
        )
        journal.transition(pending.operation_id, OperationState.AUTHORIZED)
        journal.transition(pending.operation_id, OperationState.PENDING_CONFIRMATION)

        # Simulate restart by opening a new SQLiteOperationJournal
        restarted = SQLiteOperationJournal(db)
        recovered = restarted.recover_after_restart()
        states = {op.operation_id: op.state for op in recovered}
        assert states == {
            running.operation_id: OperationState.UNCERTAIN,
            pending.operation_id: OperationState.CANCELLED,
        }


class TestScenarioIProviderFailuresAndErrorEvents:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("status_code", [401, 403, 429, 500])
    async def test_scenario_i_http_error_isolation_and_error_event_publication(
        self, sample_settings: Settings, status_code: int
    ) -> None:
        mock_bridge = AsyncMock()
        mock_bridge.connect = AsyncMock(return_value=[])
        mock_bridge.close = AsyncMock()
        sample_settings.llm_cascade = ["google:gemini-3.8-flash"]
        sample_settings.gemini_attempts = 1

        bus = EventBus()
        seen_errors: list[ErrorEvent] = []
        bus.subscribe("error", lambda evt: seen_errors.append(evt))

        agent = TrokoAgent(sample_settings, mock_bridge, event_bus=bus)
        agent._cascade._client = MagicMock()
        agent._initialized = True
        agent._cascade._client.models.generate_content.side_effect = genai_errors.APIError(
            status_code,
            {"error": {"code": status_code, "message": "provider failure", "status": "ERROR"}},
            None,
        )

        reply = await agent.process_turn("Hola")
        assert len(seen_errors) == 1
        if status_code == 429:
            assert seen_errors[0].code == "quota_exhausted"
        else:
            assert seen_errors[0].code == "provider_unavailable"
        assert "provider failure" not in reply
        assert len(agent.history.messages) == 0  # failed turn rolled back cleanly
