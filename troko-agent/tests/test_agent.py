"""Unit tests for troko_agent.agent — lifecycle, FC loop, silence guard & study flow."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from google.genai import errors as genai_errors
from google.genai import types
from troko_agent.agent import TrokoAgent
from troko_agent.core.events import AgentState, AssistantTextEvent, EventBus
from troko_agent.core.state_machine import PendingToolCall

from tests.conftest import make_gemini_response


@pytest.fixture()
def mock_bridge() -> AsyncMock:
    b = AsyncMock()
    b.connect = AsyncMock(return_value=[types.Tool(function_declarations=[])])
    b.close = AsyncMock()
    b.call_tool = AsyncMock(return_value='{"ok": true}')
    b.requires_confirmation = MagicMock(return_value=False)
    b.server_for = MagicMock(return_value="vitaos")
    return b


@pytest.fixture()
def agent(sample_settings, mock_bridge) -> TrokoAgent:
    sample_settings.llm_cascade = ["google:gemini-3.8-flash"]
    a = TrokoAgent(sample_settings, mock_bridge, event_bus=EventBus())
    a._cascade._client = MagicMock()
    a._initialized = True
    return a


# ── lifecycle ──────────────────────────────────────────────────────────


class TestLifecycle:
    @pytest.mark.asyncio
    async def test_initialize_configures_gemini_client_and_requests(
        self, sample_settings, mock_bridge
    ) -> None:
        mapped_tools = [
            types.Tool(
                function_declarations=[
                    types.FunctionDeclaration(name="get_tasks_today", description="Tasks")
                ]
            )
        ]
        mock_bridge.connect.return_value = mapped_tools

        with patch("troko_agent.llm.cascade.genai.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client_cls.return_value = mock_client

            ag = TrokoAgent(sample_settings, mock_bridge)
            await ag.initialize()

        mock_bridge.connect.assert_awaited_once()
        client_kwargs = mock_client_cls.call_args.kwargs
        assert client_kwargs["api_key"] == "test-key-not-real"
        assert client_kwargs["http_options"].timeout == 30_000
        assert client_kwargs["http_options"].retry_options.attempts == 1

        mock_client.models.generate_content.return_value = make_gemini_response(text="Hola.")
        try:
            assert await ag.process_turn("Hola") == "Hola."
        finally:
            await ag.shutdown()
        request = mock_client.models.generate_content.call_args.kwargs
        assert request["model"] == "gemini-3.1-flash-lite"
        assert request["config"].thinking_config.thinking_budget == 0
        assert request["config"].tools == mapped_tools
        assert "Troko" in request["config"].system_instruction

    @pytest.mark.asyncio
    async def test_initialize_restores_history_but_discards_pending_approval(
        self, sample_settings, mock_bridge
    ) -> None:
        first = TrokoAgent(sample_settings, mock_bridge, event_bus=EventBus())
        with patch("troko_agent.llm.cascade.genai.Client"):
            await first.initialize()

        first.history.add_user("Conserva este mensaje")
        first.state_machine.add_pending_call(
            PendingToolCall(id="call-1", name="trash_file", args={"path": "/tmp/demo"})
        )
        await first.shutdown()

        second_bridge = AsyncMock()
        second_bridge.connect = AsyncMock(return_value=[])
        second_bridge.close = AsyncMock()
        second = TrokoAgent(sample_settings, second_bridge, event_bus=EventBus())
        with patch("troko_agent.llm.cascade.genai.Client"):
            await second.initialize()

        assert [message.content for message in second.history.messages] == [
            "Conserva este mensaje"
        ]
        assert second.state_machine.has_pending is False
        assert second.state is AgentState.IDLE
        await second.shutdown()

    @pytest.mark.asyncio
    async def test_shutdown_closes_bridge(self, agent, mock_bridge) -> None:
        await agent.shutdown()
        mock_bridge.close.assert_awaited_once()


# ── basic turns & multi-step chains ────────────────────────────────────


class TestProcessTurn:
    @pytest.mark.asyncio
    async def test_text_only_response(self, agent) -> None:
        agent._cascade._client.models.generate_content.return_value = make_gemini_response(
            text="Hola Julio, ¿en qué te ayudo?"
        )
        result = await agent.process_turn("Hola")
        assert "Hola Julio" in result

    @pytest.mark.asyncio
    async def test_single_function_call(self, agent, mock_bridge) -> None:
        mock_bridge.call_tool.return_value = '{"tasks": ["Álgebra"]}'

        agent._cascade._client.models.generate_content.side_effect = [
            make_gemini_response(function_calls=[("get_tasks_today", {})]),
            make_gemini_response(text="Tienes pendiente Álgebra."),
        ]

        result = await agent.process_turn("¿Qué tengo pendiente?")
        assert "Álgebra" in result
        mock_bridge.call_tool.assert_called_once_with("get_tasks_today", {})

    @pytest.mark.asyncio
    async def test_function_call_with_args(self, agent, mock_bridge) -> None:
        mock_bridge.call_tool.return_value = '{"path": "01 Inbox/Inbox - Rust.md"}'

        agent._cascade._client.models.generate_content.side_effect = [
            make_gemini_response(
                function_calls=[
                    ("capture_inbox", {"title": "Revisar Rust", "body": "Tutorial"})
                ]
            ),
            make_gemini_response(text="Anotado en tu Inbox."),
        ]

        result = await agent.process_turn("Anota revisar tutorial de Rust")
        assert "Inbox" in result or "Anotado" in result
        mock_bridge.call_tool.assert_called_once_with(
            "capture_inbox", {"title": "Revisar Rust", "body": "Tutorial"}
        )

    @pytest.mark.asyncio
    async def test_chained_multi_step_exceeding_legacy_limit_of_5(
        self, agent, mock_bridge
    ) -> None:
        """Bug #6: 7 sequential tool steps complete cleanly within max_tool_iterations=12."""
        mock_bridge.call_tool.return_value = '{"ok": true}'
        agent._cascade._client.models.generate_content.side_effect = [
            *[make_gemini_response(function_calls=[("get_tasks_today", {})]) for _ in range(7)],
            make_gemini_response(text="Todas las 7 acciones completadas."),
        ]

        result = await agent.process_turn("Revisa X, lee Y y ejecuta Z")
        assert mock_bridge.call_tool.call_count == 7
        assert "completadas" in result

    @pytest.mark.asyncio
    async def test_max_iterations_safety(self, agent, mock_bridge) -> None:
        agent._cascade._client.models.generate_content.return_value = make_gemini_response(
            function_calls=[("get_tasks_today", {})]
        )
        result = await agent.process_turn("loop")
        assert "límite" in result.lower()
        assert mock_bridge.call_tool.call_count == agent._settings.max_tool_iterations

    @pytest.mark.asyncio
    async def test_empty_text_returns_fallback(self, agent) -> None:
        agent._cascade._client.models.generate_content.return_value = make_gemini_response(text="")
        result = await agent.process_turn("Silencio")
        assert result == "(sin respuesta)"

    @pytest.mark.asyncio
    async def test_none_candidates_returns_fallback(self, agent) -> None:
        empty_resp = MagicMock()
        empty_resp.candidates = None
        agent._cascade._client.models.generate_content.return_value = empty_resp
        result = await agent.process_turn("Algo")
        assert result == "(sin respuesta)"

    @pytest.mark.asyncio
    async def test_uninitialized_chat_returns_error(self, sample_settings, mock_bridge) -> None:
        ag = TrokoAgent(sample_settings, mock_bridge)
        result = await ag.process_turn("Hola")
        assert "error" in result.lower()

    @pytest.mark.asyncio
    async def test_unexpected_exception_returns_generic_error_without_details(self, agent) -> None:
        agent._cascade._client.models.generate_content.side_effect = Exception(
            "secreto-interno 503"
        )
        result = await agent.process_turn("Hola")
        assert "error" in result.lower()
        assert "503" not in result and "secreto" not in result


# ── Bug #5: silence / VAD timeout guard ────────────────────────────────


class TestSilenceGuard:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "synthetic",
        ["", "   ", "User didn't respond yet.", "user didn't respond yet"],
    )
    async def test_silence_markers_never_enter_history_llm_or_tts(
        self, agent, synthetic: str
    ) -> None:
        assistant_events: list[AssistantTextEvent] = []
        agent.event_bus.subscribe("assistant_text", assistant_events.append)
        await agent.state_machine.transition(AgentState.LISTENING)

        reply = await agent.process_turn(synthetic)

        assert reply == ""
        assert agent.state == AgentState.IDLE
        assert agent.history.messages == []
        assert assistant_events == []
        agent._cascade._client.models.generate_content.assert_not_called()

    @pytest.mark.asyncio
    async def test_handle_silence_timeout_transitions_listening_to_idle_silently(
        self, agent
    ) -> None:
        await agent.state_machine.transition(AgentState.LISTENING)
        await agent.handle_silence_timeout()
        assert agent.state == AgentState.IDLE
        assert agent.history.messages == []


# ── study record confirmation flow ─────────────────────────────────────


class TestConfirmationFlow:
    @pytest.mark.asyncio
    async def test_confirmed_batch_recovers_state_and_continues_after_tool_exception(
        self, agent, mock_bridge
    ) -> None:
        first = PendingToolCall(id="call-1", name="get_tasks_today", args={})
        second = PendingToolCall(
            id="call-2", name="get_project_status", args={"project_name": "Troko"}
        )
        pending = agent.state_machine.add_pending_call(first)
        agent.state_machine.add_pending_call(second)
        await agent.state_machine.finalize_pending_prompt("¿Ejecuto ambas consultas?")
        mock_bridge.call_tool.side_effect = [
            RuntimeError("secreto-interno: conexión rota"),
            '{"ok": true}',
        ]

        result = await agent.resolve_confirmation(pending.action_id, "approve", "gui")

        assert "error" in result.lower()
        assert "RuntimeError" in result
        assert "secreto-interno" not in result
        assert mock_bridge.call_tool.await_count == 2
        assert agent.state == AgentState.IDLE

    @pytest.mark.asyncio
    async def test_save_then_confirm(self, agent, mock_bridge) -> None:
        """Turn 1: save_study_record -> draft. Turn 2: confirm deterministically."""
        mock_bridge.call_tool.side_effect = [
            '{"staging_path": "/tmp/draft.md", "content_preview": "Álgebra 45 min"}',
            '{"final_path": "04 Estudios/Record.md", "status": "confirmed"}',
        ]
        agent._cascade._client.models.generate_content.side_effect = [
            make_gemini_response(
                function_calls=[
                    (
                        "save_study_record",
                        {
                            "subject": "Álgebra",
                            "hours": 0.75,
                            "difficulty": 6,
                            "performance": 80,
                            "activity": "Ejercicios cap 3",
                        },
                    )
                ]
            ),
            make_gemini_response(
                text="Preparé un registro de Álgebra: 45 minutos, dificultad 6. ¿Lo confirmo?"
            ),
        ]

        r1 = await agent.process_turn("Registra Álgebra 45 minutos dificultad 6")
        assert "confirmo" in r1.lower() or "álgebra" in r1.lower()
        assert agent.state == AgentState.AWAITING_CONFIRMATION

        r2 = await agent.process_turn("Sí, confírmalo")
        assert "guardado" in r2.lower()
        mock_bridge.call_tool.assert_called_with(
            "confirm_study_record", {"staging_path": "/tmp/draft.md"}
        )

    @pytest.mark.asyncio
    async def test_save_then_discard(self, agent, mock_bridge) -> None:
        """Turn 1: save_study_record -> draft. Turn 2: discard deterministically."""
        mock_bridge.call_tool.side_effect = [
            '{"staging_path": "/tmp/draft.md"}',
            '{"status": "discarded"}',
        ]
        agent._cascade._client.models.generate_content.side_effect = [
            make_gemini_response(
                function_calls=[
                    (
                        "save_study_record",
                        {
                            "subject": "Álgebra",
                            "hours": 0.5,
                            "difficulty": 4,
                            "performance": 90,
                        },
                    )
                ]
            ),
            make_gemini_response(text="Borrador listo. ¿Lo confirmo?"),
        ]
        await agent.process_turn("Registra Álgebra 30 min")

        r2 = await agent.process_turn("No, descártalo")
        assert "cancelada" in r2.lower()
        mock_bridge.call_tool.assert_called_with(
            "discard_study_record", {"staging_path": "/tmp/draft.md"}
        )


# ── tool error handling ────────────────────────────────────────────────


class TestToolErrors:
    @pytest.mark.asyncio
    async def test_obsidian_down_error_fed_to_gemini(self, agent, mock_bridge) -> None:
        mock_bridge.call_tool.return_value = (
            "[ERROR] Tool 'get_tasks_today' failed: ConnectionRefusedError"
        )

        agent._cascade._client.models.generate_content.side_effect = [
            make_gemini_response(function_calls=[("get_tasks_today", {})]),
            make_gemini_response(
                text="No puedo acceder a VitaOS porque Obsidian no está abierto."
            ),
        ]

        result = await agent.process_turn("¿Qué tengo pendiente?")
        assert "Obsidian" in result or "no puedo" in result.lower()


# ── transient error retries ────────────────────────────────────────────


def _server_error(code: int) -> genai_errors.ServerError:
    return genai_errors.ServerError(
        code, {"error": {"code": code, "message": "boom", "status": "UNAVAILABLE"}}
    )


class TestRetries:
    @pytest.mark.asyncio
    async def test_retries_503_then_succeeds_with_backoff(self, agent) -> None:
        agent._cascade._client.models.generate_content.side_effect = [
            _server_error(503),
            _server_error(504),
            make_gemini_response(text="Listo, Julio."),
        ]
        with patch("troko_agent.llm.cascade.asyncio.sleep", new_callable=AsyncMock) as sleep:
            result = await agent.process_turn("Hola")

        assert result == "Listo, Julio."
        assert agent._cascade._client.models.generate_content.call_count == 3
        assert [c.args[0] for c in sleep.await_args_list] == [1.0, 2.0]

    @pytest.mark.asyncio
    async def test_exhausted_retries_return_spoken_message(self, agent) -> None:
        agent._cascade._client.models.generate_content.side_effect = _server_error(503)
        with patch("troko_agent.llm.cascade.asyncio.sleep", new_callable=AsyncMock):
            result = await agent.process_turn("Hola")

        assert (
            agent._cascade._client.models.generate_content.call_count
            == agent._settings.gemini_attempts
        )
        assert "no están disponibles" in result
        assert "503" not in result

    @pytest.mark.asyncio
    async def test_non_transient_error_is_not_retried(self, agent) -> None:
        agent._cascade._client.models.generate_content.side_effect = genai_errors.ClientError(
            400, {"error": {"code": 400, "message": "bad", "status": "INVALID_ARGUMENT"}}
        )
        with patch("troko_agent.llm.cascade.asyncio.sleep", new_callable=AsyncMock) as sleep:
            result = await agent.process_turn("Hola")

        assert agent._cascade._client.models.generate_content.call_count == 1
        sleep.assert_not_awaited()
        assert "no están disponibles" in result

    @pytest.mark.asyncio
    async def test_attempts_setting_of_one_disables_retry(self, agent) -> None:
        agent._settings.gemini_attempts = 1
        agent._cascade._client.models.generate_content.side_effect = _server_error(503)
        with patch("troko_agent.llm.cascade.asyncio.sleep", new_callable=AsyncMock) as sleep:
            await agent.process_turn("Hola")

        assert agent._cascade._client.models.generate_content.call_count == 1
        sleep.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_retry_after_tool_call_does_not_rerun_the_tool(
        self, agent, mock_bridge
    ) -> None:
        agent._cascade._client.models.generate_content.side_effect = [
            make_gemini_response(function_calls=[("get_tasks_today", {})]),
            _server_error(503),
            make_gemini_response(text="Tienes Álgebra."),
        ]
        with patch("troko_agent.llm.cascade.asyncio.sleep", new_callable=AsyncMock):
            result = await agent.process_turn("¿Qué tengo pendiente?")

        assert "Álgebra" in result
        mock_bridge.call_tool.assert_called_once_with("get_tasks_today", {})


class TestFunctionsPrefixNormalization:
    @pytest.mark.asyncio
    async def test_agent_normalizes_functions_prefix_before_dispatch_and_in_history(
        self, agent, mock_bridge
    ) -> None:
        mock_bridge.call_tool.return_value = '{"ok": true, "matches": ["~/Documentos/VitaOS/E.A.E.P.pdf"]}'
        agent._cascade._client.models.generate_content.side_effect = [
            make_gemini_response(
                function_calls=[
                    ("functions/find_files", {"query": "E.A.E.P", "root": "~/Documentos/VitaOS"})
                ]
            ),
            make_gemini_response(text="Encontré E.A.E.P.pdf en VitaOS."),
        ]

        result = await agent.process_turn("Busca E.A.E.P.pdf en VitaOS")

        assert "E.A.E.P.pdf" in result
        mock_bridge.requires_confirmation.assert_called_once_with("find_files")
        mock_bridge.call_tool.assert_awaited_once_with(
            "find_files", {"query": "E.A.E.P", "root": "~/Documentos/VitaOS"}
        )
        tool_call_msg = next(m for m in agent.history.messages if m.tool_calls)
        tool_result_msg = next(m for m in agent.history.messages if m.tool_result is not None)
        assert tool_call_msg.tool_calls[0].name == "find_files"
        assert tool_call_msg.google_raw_content is None
        assert tool_result_msg.tool_result.name == "find_files"

    @pytest.mark.asyncio
    async def test_agent_normalizes_functions_prefix_for_destructive_tool_confirmation(
        self, agent, mock_bridge
    ) -> None:
        mock_bridge.requires_confirmation.side_effect = lambda name: name == "move_file"
        mock_bridge.call_tool.return_value = (
            '{"ok": true, "moved": "~/Documentos/VitaOS/05 References/E.A.E.P.pdf"}'
        )
        agent._cascade._client.models.generate_content.side_effect = [
            make_gemini_response(
                function_calls=[
                    (
                        "functions/move_file",
                        {
                            "src": "~/Documentos/VitaOS/E.A.E.P.pdf",
                            "dst": "~/Documentos/VitaOS/05 References/E.A.E.P.pdf",
                        },
                    )
                ]
            ),
            make_gemini_response(text="¿Muevo E.A.E.P.pdf a 05 References?"),
        ]

        r1 = await agent.process_turn("Mueve E.A.E.P.pdf a 05 References")
        assert "¿Muevo" in r1
        assert agent.state == AgentState.AWAITING_CONFIRMATION
        assert agent.pending_actions == [
            {
                "name": "move_file",
                "args": {
                    "src": "~/Documentos/VitaOS/E.A.E.P.pdf",
                    "dst": "~/Documentos/VitaOS/05 References/E.A.E.P.pdf",
                },
            }
        ]
        mock_bridge.call_tool.assert_not_awaited()

        r2 = await agent.process_turn("Sí")
        assert "Moví" in r2
        mock_bridge.call_tool.assert_awaited_once_with(
            "move_file",
            {
                "src": "~/Documentos/VitaOS/E.A.E.P.pdf",
                "dst": "~/Documentos/VitaOS/05 References/E.A.E.P.pdf",
            },
        )

    @pytest.mark.asyncio
    async def test_agent_normalizes_functions_prefix_for_two_step_organize_tracking(
        self, agent, mock_bridge
    ) -> None:
        mock_bridge.requires_confirmation.side_effect = lambda name: name == "apply_organize"
        mock_bridge.call_tool.side_effect = [
            '{"ok": true, "plan_id": "20261204-191500-abc123", "total_moves": 2}',
            '{"ok": true, "moved": 2}',
        ]
        agent._cascade._client.models.generate_content.side_effect = [
            make_gemini_response(
                function_calls=[("functions/propose_organize", {"path": "~/Descargas"})]
            ),
            make_gemini_response(text="Tengo un plan de 2 movimientos. ¿Lo aplico?"),
        ]

        r1 = await agent.process_turn("Organiza Descargas")
        assert "¿Lo aplico?" in r1
        assert agent.pending_actions == [
            {"name": "apply_organize", "args": {"plan_id": "20261204-191500-abc123"}}
        ]
        r2 = await agent.process_turn("Sí")
        assert "2 archivos" in r2
        mock_bridge.call_tool.assert_awaited_with(
            "apply_organize", {"plan_id": "20261204-191500-abc123"}
        )


class _FakeRegistryView:
    def to_google_tools(self): return []
    def to_openai_tools(self, *, compact=True): return []


def _enable_registry_routing(mock_bridge, specs_by_query):
    mock_bridge.specs = {s.exposed_name: s for items in specs_by_query.values() for s in items}
    view_calls = []
    mock_bridge.search_tools = MagicMock(side_effect=lambda q, limit=6: specs_by_query.get(q, [])[:limit])
    mock_bridge.tool_view = MagicMock(side_effect=lambda names, *, include_discovery=True: (view_calls.append(set(names)), _FakeRegistryView())[1])
    return view_calls


class TestDynamicToolRouting:
    @pytest.mark.asyncio
    async def test_dynamic_discovery_adds_tool_and_executes_it(self, agent, mock_bridge):
        save_tool = SimpleNamespace(exposed_name="save_study_record", server_name="vitaos", description="Guarda un registro de estudio")
        view_calls = _enable_registry_routing(mock_bridge, {"guardar registro": [save_tool]})
        agent._cascade._client.models.generate_content.side_effect = [
            make_gemini_response(function_calls=[("discover_tools", {"query": "guardar registro"})]),
            make_gemini_response(function_calls=[("save_study_record", {"record": "Álgebra"})]),
            make_gemini_response(text="Registro guardado."),
        ]
        result = await agent.process_turn("Quiero guardar un registro")
        assert "guardado" in result.lower()
        mock_bridge.call_tool.assert_awaited_once_with("save_study_record", {"record": "Álgebra"})
        assert any("save_study_record" in names for names in view_calls)

    @pytest.mark.asyncio
    async def test_dynamic_discovery_handles_no_matching_tools(self, agent, mock_bridge):
        unrelated_tool = SimpleNamespace(
            exposed_name="get_tasks_today",
            server_name="vitaos",
            description="Obtiene las tareas de hoy",
        )
        _enable_registry_routing(
            mock_bridge,
            {"consultar tareas": [unrelated_tool]},
        )
        agent._cascade._client.models.generate_content.side_effect = [
            make_gemini_response(function_calls=[("discover_tools", {"query": "herramienta inexistente"})]),
            make_gemini_response(text="No encontré una herramienta para esa tarea."),
        ]
        result = await agent.process_turn("Haz algo que no existe")
        assert "no encontré" in result.lower()
        mock_bridge.call_tool.assert_not_awaited()
        assert mock_bridge.search_tools.call_count == 2

    @pytest.mark.asyncio
    async def test_discovered_destructive_tool_requires_confirmation(self, agent, mock_bridge):
        move_tool = SimpleNamespace(exposed_name="move_file", server_name="pc", description="Mueve un archivo")
        _enable_registry_routing(mock_bridge, {"mover archivo": [move_tool]})
        mock_bridge.requires_confirmation.side_effect = lambda name: name == "move_file"
        agent._cascade._client.models.generate_content.side_effect = [
            make_gemini_response(function_calls=[("discover_tools", {"query": "mover archivo"})]),
            make_gemini_response(function_calls=[("move_file", {"source": "a.pdf", "destination": "b.pdf"})]),
            make_gemini_response(text="Necesito tu confirmación para continuar."),
        ]
        await agent.process_turn("Quiero mover archivo")
        assert agent._state_machine.has_pending
        mock_bridge.call_tool.assert_not_awaited()
        await agent.process_turn("Sí")
        mock_bridge.call_tool.assert_awaited_once_with("move_file", {"source": "a.pdf", "destination": "b.pdf"})
        assert not agent._state_machine.has_pending
