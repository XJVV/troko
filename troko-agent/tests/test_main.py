"""Unit tests for troko_agent.cli.app & main — CLI flags, --text loop, summaries."""

from __future__ import annotations

import subprocess
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from troko_agent.cli.app import _tools_summary
from troko_agent.config import ConfigError
from troko_agent.main import _cascade_summary, _startup_greeting, main, run


class TestCLIFlags:
    def test_help_flag_documents_modes(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "troko_agent.main", "--help"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert "--text" in proc.stdout
        assert "--serve" in proc.stdout
        assert "--no-ws" in proc.stdout


class TestTextModeLoop:
    @pytest.mark.asyncio
    async def test_text_mode_skips_audio_and_handles_exit_keyword(
        self, sample_settings
    ) -> None:
        mock_agent = AsyncMock()
        mock_agent.initialize = AsyncMock()
        mock_agent.process_turn = AsyncMock(return_value="Tienes Álgebra.")
        mock_agent.shutdown = AsyncMock()

        outputs: list[str] = []
        inputs = iter(["", "¿Qué tengo hoy?", "adiós"])

        with (
            patch("troko_agent.cli.app.Settings", return_value=sample_settings),
            patch("troko_agent.cli.app.ToolRegistry"),
            patch("troko_agent.cli.app.TrokoAgent", return_value=mock_agent),
            patch("troko_agent.cli.app._text_input", side_effect=lambda: next(inputs)),
            patch("troko_agent.cli.app._text_output", side_effect=outputs.append),
        ):
            await run(text_mode=True, enable_ws=False)

        mock_agent.initialize.assert_awaited_once()
        mock_agent.process_turn.assert_awaited_once_with("¿Qué tengo hoy?")
        mock_agent.shutdown.assert_awaited_once()
        assert outputs == [
            "Listo Julio, ¿qué necesitas?",
            "Tienes Álgebra.",
            "Hasta luego Julio.",
        ]

    @pytest.mark.asyncio
    async def test_text_mode_exits_cleanly_on_eof(self, sample_settings) -> None:
        mock_agent = AsyncMock()
        mock_agent.initialize = AsyncMock()
        mock_agent.shutdown = AsyncMock()

        with (
            patch("troko_agent.cli.app.Settings", return_value=sample_settings),
            patch("troko_agent.cli.app.ToolRegistry"),
            patch("troko_agent.cli.app.TrokoAgent", return_value=mock_agent),
            patch("troko_agent.cli.app._text_input", return_value=None),
            patch("troko_agent.cli.app._text_output"),
        ):
            await run(text_mode=True, enable_ws=False)

        mock_agent.initialize.assert_awaited_once()
        mock_agent.shutdown.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_shutdown_runs_even_if_initialize_fails(self, sample_settings) -> None:
        mock_agent = AsyncMock()
        mock_agent.initialize = AsyncMock(side_effect=RuntimeError("boom"))
        mock_agent.shutdown = AsyncMock()

        with (
            patch("troko_agent.cli.app.Settings", return_value=sample_settings),
            patch("troko_agent.cli.app.ToolRegistry"),
            patch("troko_agent.cli.app.TrokoAgent", return_value=mock_agent),
            pytest.raises(RuntimeError, match="boom"),
        ):
            await run(text_mode=True, enable_ws=False)

        mock_agent.shutdown.assert_awaited_once()


class TestStartupGreeting:
    def test_plain_greeting_when_everything_started(self) -> None:
        assert _startup_greeting({}) == "Listo Julio, ¿qué necesitas?"

    def test_names_one_failed_module(self) -> None:
        assert _startup_greeting({"pc-control": "boom"}) == (
            "Listo Julio, pero no pude iniciar el módulo pc-control. ¿Qué necesitas?"
        )

    def test_names_several_failed_modules_without_error_details(self) -> None:
        text = _startup_greeting({"pc": "FileNotFoundError: /x", "memory": "x", "tg": "y"})
        assert "los módulos pc, memory y tg" in text
        assert "FileNotFoundError" not in text

    @pytest.mark.asyncio
    async def test_failed_module_is_announced_and_loop_still_runs(self, sample_settings) -> None:
        mock_agent = AsyncMock()
        mock_agent.process_turn = AsyncMock(return_value="Listo.")
        bridge = MagicMock(
            failed_servers={"pc": "FileNotFoundError: /x"},
            server_tool_counts={"vitaos": 10},
        )
        outputs: list[str] = []

        with (
            patch("troko_agent.cli.app.Settings", return_value=sample_settings),
            patch("troko_agent.cli.app.ToolRegistry", return_value=bridge),
            patch("troko_agent.cli.app.TrokoAgent", return_value=mock_agent),
            patch("troko_agent.cli.app._text_input", return_value=None),
            patch("troko_agent.cli.app._text_output", side_effect=outputs.append),
        ):
            await run(text_mode=True, enable_ws=False)

        assert outputs == ["Listo Julio, pero no pude iniciar el módulo pc. ¿Qué necesitas?"]
        mock_agent.shutdown.assert_awaited_once()


class TestConfigErrorExit:
    def test_broken_servers_json_exits_with_code_2_and_message(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "argv", ["troko", "--text"])
        with (
            patch(
                "troko_agent.cli.app.run", AsyncMock(side_effect=ConfigError("servers.json roto"))
            ),
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 2
        assert "servers.json roto" in capsys.readouterr().err


class TestSummaries:
    def test_lists_google_models_only_without_a_groq_key(self, sample_settings) -> None:
        assert _cascade_summary(sample_settings) == "3 en Google AI Studio"

    def test_adds_groq_models_when_a_key_is_configured(self, sample_settings) -> None:
        sample_settings.groq_api_key = "gsk_x"
        assert _cascade_summary(sample_settings) == "3 en Google AI Studio + 2 en Groq"

    def test_tools_summary_reports_exact_counts_per_server(self) -> None:
        reg = MagicMock(server_tool_counts={"vitaos": 10, "pc": 13})
        assert _tools_summary(reg) == "23 herramientas: vitaos=10, pc=13"
