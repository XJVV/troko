"""Unit tests for troko_agent.main — CLI flags and --text loop."""

from __future__ import annotations

import subprocess
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from troko_agent.main import run


class TestCLIFlags:
    def test_help_flag_documents_text_mode(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "troko_agent.main", "--help"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert "--text" in proc.stdout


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
            patch("troko_agent.main.Settings", return_value=sample_settings),
            patch("troko_agent.main.MCPBridge"),
            patch("troko_agent.main.TrokoAgent", return_value=mock_agent),
            patch("troko_agent.main._text_input", side_effect=lambda: next(inputs)),
            patch("troko_agent.main._text_output", side_effect=outputs.append),
        ):
            await run(text_mode=True)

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
            patch("troko_agent.main.Settings", return_value=sample_settings),
            patch("troko_agent.main.MCPBridge"),
            patch("troko_agent.main.TrokoAgent", return_value=mock_agent),
            patch("troko_agent.main._text_input", return_value=None),
            patch("troko_agent.main._text_output"),
        ):
            await run(text_mode=True)

        mock_agent.initialize.assert_awaited_once()
        mock_agent.shutdown.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_shutdown_runs_even_if_initialize_fails(self, sample_settings) -> None:
        mock_agent = AsyncMock()
        mock_agent.initialize = AsyncMock(side_effect=RuntimeError("boom"))
        mock_agent.shutdown = AsyncMock()

        with (
            patch("troko_agent.main.Settings", return_value=sample_settings),
            patch("troko_agent.main.MCPBridge"),
            patch("troko_agent.main.TrokoAgent", return_value=mock_agent),
            pytest.raises(RuntimeError, match="boom"),
        ):
            await run(text_mode=True)

        mock_agent.shutdown.assert_awaited_once()
