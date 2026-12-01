"""Unit tests for troko_agent.config."""

from __future__ import annotations

from pathlib import Path

import pytest

from troko_agent.config import Settings


class TestSettingsDefaults:
    def test_loads_api_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GEMINI_API_KEY", "k-123")
        s = Settings(_env_file=None, gemini_api_key="k-123")
        assert s.gemini_api_key == "k-123"

    def test_default_sample_rate(self, sample_settings: Settings) -> None:
        assert sample_settings.sample_rate == 16_000

    def test_default_silence_threshold(self, sample_settings: Settings) -> None:
        assert sample_settings.silence_threshold == 0.018

    def test_default_whisper_model(self, sample_settings: Settings) -> None:
        assert sample_settings.whisper_model == "base"

    def test_default_gemini_model(self, sample_settings: Settings) -> None:
        assert sample_settings.gemini_model == "gemini-3.5-flash"

    def test_default_thinking_budget(self, sample_settings: Settings) -> None:
        assert sample_settings.gemini_thinking_budget == 0

    def test_default_piper_length_scale(self, sample_settings: Settings) -> None:
        assert sample_settings.piper_length_scale == 0.88

    def test_hardened_gemini_defaults(self, sample_settings: Settings) -> None:
        assert sample_settings.gemini_timeout == 30_000
        assert sample_settings.gemini_attempts == 3

    def test_whisper_initial_prompt_has_domain_terms(self, sample_settings: Settings) -> None:
        for term in ("Troko", "VitaOS", "Obsidian", "Inbox", "Julio"):
            assert term in sample_settings.whisper_initial_prompt

    def test_exit_keywords_contains_adios(self, sample_settings: Settings) -> None:
        assert "adiós" in sample_settings.exit_keywords

    def test_system_prompt_mentions_troko(self, sample_settings: Settings) -> None:
        assert "Troko" in sample_settings.system_prompt

    def test_system_prompt_forbids_auto_confirm(self, sample_settings: Settings) -> None:
        assert "No confirmes ni descartes" in sample_settings.system_prompt


class TestSettingsValidation:
    def test_missing_api_key_raises(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        # Prevent pydantic-settings from reading the real .env file
        monkeypatch.chdir(tmp_path)
        with pytest.raises(Exception):
            Settings()
