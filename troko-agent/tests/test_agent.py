"""Unit tests for troko_agent.agent — lifecycle, FC loop & confirmation flow."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from google.genai import errors as genai_errors
from google.genai import types

from tests.conftest import make_gemini_response
from troko_agent.agent import TrokoAgent


@pytest.fixture()
def mock_bridge() -> AsyncMock:
    b = AsyncMock()
    b.connect = AsyncMock(return_value=[types.Tool(function_declarations=[])])
    b.close = AsyncMock()
    b.call_tool = AsyncMock(return_value='{"ok": true}')
    b.requires_confirmation = MagicMock(return_value=False)
    return b


@pytest.fixture()
def agent(sample_settings, mock_bridge) -> TrokoAgent:
    # One-model cascade keeps these tests about the FC loop deterministic;
    # rotation across models is covered in test_llm_cascade.py.
    sample_settings.llm_cascade = ["google:gemini-3.8-flash"]
    a = TrokoAgent(sample_settings, mock_bridge)
    a._client = MagicMock()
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

        with patch("troko_agent.agent.genai.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client_cls.return_value = mock_client

            ag = TrokoAgent(sample_settings, mock_bridge)
            await ag.initialize()

        mock_bridge.connect.assert_awaited_once()
        client_kwargs = mock_client_cls.call_args.kwargs
        assert client_kwargs["api_key"] == "test-key-not-real"
        assert client_kwargs["http_options"].timeout == 30_000
        # Retries and fallbacks are done by TrokoAgent; the SDK must not add its own layer.
        assert client_kwargs["http_options"].retry_options.attempts == 1

        mock_client.models.generate_content.return_value = make_gemini_response(text="Hola.")
        try:
            assert await ag.process_turn("Hola") == "Hola."
        finally:
            await ag.shutdown()
        request = mock_client.models.generate_content.call_args.kwargs
        assert request["model"] == "gemini-3.5-flash-lite"  # head of the default Google cascade
        assert request["config"].thinking_config.thinking_budget == 0
        assert request["config"].tools == mapped_tools
        assert "Troko" in request["config"].system_instruction

    @pytest.mark.asyncio
    async def test_shutdown_closes_bridge(self, agent, mock_bridge) -> None:
        await agent.shutdown()
        mock_bridge.close.assert_awaited_once()


# ── basic turns ────────────────────────────────────────────────────────


class TestProcessTurn:
    @pytest.mark.asyncio
    async def test_text_only_response(self, agent) -> None:
        agent._client.models.generate_content.return_value = make_gemini_response(
            text="Hola Julio, ¿en qué te ayudo?"
        )
        result = await agent.process_turn("Hola")
        assert "Hola Julio" in result

    @pytest.mark.asyncio
    async def test_single_function_call(self, agent, mock_bridge) -> None:
        mock_bridge.call_tool.return_value = '{"tasks": ["Álgebra"]}'

        agent._client.models.generate_content.side_effect = [
            make_gemini_response(function_calls=[("get_tasks_today", {})]),
            make_gemini_response(text="Tienes pendiente Álgebra."),
        ]

        result = await agent.process_turn("¿Qué tengo pendiente?")
        assert "Álgebra" in result
        mock_bridge.call_tool.assert_called_once_with("get_tasks_today", {})

    @pytest.mark.asyncio
    async def test_function_call_with_args(self, agent, mock_bridge) -> None:
        mock_bridge.call_tool.return_value = '{"path": "01 Inbox/Inbox - Rust.md"}'

        agent._client.models.generate_content.side_effect = [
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
    async def test_chained_function_calls(self, agent, mock_bridge) -> None:
        """Two sequential tool calls before final text."""
        mock_bridge.call_tool.side_effect = [
            '{"tasks": ["Álgebra"]}',
            '{"status": "active"}',
        ]

        agent._client.models.generate_content.side_effect = [
            make_gemini_response(function_calls=[("get_tasks_today", {})]),
            make_gemini_response(
                function_calls=[("get_project_status", {"project_name": "Huerto"})]
            ),
            make_gemini_response(text="Tienes Álgebra y el Huerto está activo."),
        ]

        result = await agent.process_turn("Resumen del día")
        assert mock_bridge.call_tool.call_count == 2
        assert "Huerto" in result

    @pytest.mark.asyncio
    async def test_max_iterations_safety(self, agent, mock_bridge) -> None:
        """FC loop stops after _MAX_FC_ITERATIONS."""
        agent._client.models.generate_content.return_value = make_gemini_response(
            function_calls=[("get_tasks_today", {})]
        )
        result = await agent.process_turn("loop")
        assert "límite" in result.lower()

    @pytest.mark.asyncio
    async def test_empty_text_returns_fallback(self, agent) -> None:
        agent._client.models.generate_content.return_value = make_gemini_response(text="")
        result = await agent.process_turn("Silencio")
        assert result == "(sin respuesta)"

    @pytest.mark.asyncio
    async def test_none_candidates_returns_fallback(self, agent) -> None:
        empty_resp = MagicMock()
        empty_resp.candidates = None
        agent._client.models.generate_content.return_value = empty_resp
        result = await agent.process_turn("Algo")
        assert result == "(sin respuesta)"

    @pytest.mark.asyncio
    async def test_uninitialized_chat_returns_error(self, sample_settings, mock_bridge) -> None:
        ag = TrokoAgent(sample_settings, mock_bridge)
        result = await ag.process_turn("Hola")
        assert "error" in result.lower()

    @pytest.mark.asyncio
    async def test_unexpected_exception_returns_generic_error_without_details(self, agent) -> None:
        agent._client.models.generate_content.side_effect = Exception("secreto-interno 503")
        result = await agent.process_turn("Hola")
        assert "error" in result.lower()
        assert "503" not in result and "secreto" not in result  # details go to the log only


# ── confirmation flow ──────────────────────────────────────────────────


class TestConfirmationFlow:
    @pytest.mark.asyncio
    async def test_save_then_confirm(self, agent, mock_bridge) -> None:
        """Turn 1: save_study_record → draft. Turn 2: confirm."""
        mock_bridge.call_tool.return_value = (
            '{"staging_path": "/tmp/draft.md", '
            '"content_preview": "Álgebra 45 min"}'
        )
        agent._client.models.generate_content.side_effect = [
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

        mock_bridge.call_tool.return_value = (
            '{"final_path": "04 Estudios/Record.md", "status": "confirmed"}'
        )
        agent._client.models.generate_content.side_effect = [
            make_gemini_response(
                function_calls=[
                    ("confirm_study_record", {"staging_path": "/tmp/draft.md"})
                ]
            ),
            make_gemini_response(text="Registro guardado."),
        ]

        r2 = await agent.process_turn("Sí, confírmalo")
        assert "guardado" in r2.lower()
        mock_bridge.call_tool.assert_called_with(
            "confirm_study_record", {"staging_path": "/tmp/draft.md"}
        )

    @pytest.mark.asyncio
    async def test_save_then_discard(self, agent, mock_bridge) -> None:
        """Turn 1: save_study_record → draft. Turn 2: discard."""
        mock_bridge.call_tool.return_value = '{"staging_path": "/tmp/draft.md"}'
        agent._client.models.generate_content.side_effect = [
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

        mock_bridge.call_tool.return_value = '{"status": "discarded"}'
        agent._client.models.generate_content.side_effect = [
            make_gemini_response(
                function_calls=[
                    ("discard_study_record", {"staging_path": "/tmp/draft.md"})
                ]
            ),
            make_gemini_response(text="Registro descartado."),
        ]

        r2 = await agent.process_turn("No, descártalo")
        assert "descartado" in r2.lower()
        mock_bridge.call_tool.assert_called_with(
            "discard_study_record", {"staging_path": "/tmp/draft.md"}
        )


# ── tool error handling ────────────────────────────────────────────────


class TestToolErrors:
    @pytest.mark.asyncio
    async def test_obsidian_down_error_fed_to_gemini(self, agent, mock_bridge) -> None:
        """Tool error string is sent back to Gemini, which verbalises it."""
        mock_bridge.call_tool.return_value = (
            "[ERROR] Tool 'get_tasks_today' failed: ConnectionRefusedError"
        )

        agent._client.models.generate_content.side_effect = [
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
        agent._client.models.generate_content.side_effect = [
            _server_error(503),
            _server_error(504),
            make_gemini_response(text="Listo, Julio."),
        ]
        with patch("troko_agent.agent.asyncio.sleep", new_callable=AsyncMock) as sleep:
            result = await agent.process_turn("Hola")

        assert result == "Listo, Julio."
        assert agent._client.models.generate_content.call_count == 3
        assert [c.args[0] for c in sleep.await_args_list] == [1.0, 2.0]

    @pytest.mark.asyncio
    async def test_exhausted_retries_return_spoken_message(self, agent) -> None:
        agent._client.models.generate_content.side_effect = _server_error(503)
        with patch("troko_agent.agent.asyncio.sleep", new_callable=AsyncMock):
            result = await agent.process_turn("Hola")

        assert agent._client.models.generate_content.call_count == agent._settings.gemini_attempts
        assert "no están disponibles" in result
        assert "503" not in result  # never read raw error text aloud

    @pytest.mark.asyncio
    async def test_non_transient_error_is_not_retried(self, agent) -> None:
        agent._client.models.generate_content.side_effect = genai_errors.ClientError(
            400, {"error": {"code": 400, "message": "bad", "status": "INVALID_ARGUMENT"}}
        )
        with patch("troko_agent.agent.asyncio.sleep", new_callable=AsyncMock) as sleep:
            result = await agent.process_turn("Hola")

        assert agent._client.models.generate_content.call_count == 1
        sleep.assert_not_awaited()
        assert "no están disponibles" in result

    @pytest.mark.asyncio
    async def test_attempts_setting_of_one_disables_retry(self, agent) -> None:
        agent._settings.gemini_attempts = 1
        agent._client.models.generate_content.side_effect = _server_error(503)
        with patch("troko_agent.agent.asyncio.sleep", new_callable=AsyncMock) as sleep:
            await agent.process_turn("Hola")

        assert agent._client.models.generate_content.call_count == 1
        sleep.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_retry_after_tool_call_does_not_rerun_the_tool(
        self, agent, mock_bridge
    ) -> None:
        agent._client.models.generate_content.side_effect = [
            make_gemini_response(function_calls=[("get_tasks_today", {})]),
            _server_error(503),
            make_gemini_response(text="Tienes Álgebra."),
        ]
        with patch("troko_agent.agent.asyncio.sleep", new_callable=AsyncMock):
            result = await agent.process_turn("¿Qué tengo pendiente?")

        assert "Álgebra" in result
        mock_bridge.call_tool.assert_called_once_with("get_tasks_today", {})
