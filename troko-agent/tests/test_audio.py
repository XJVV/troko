"""Unit tests for troko_agent.audio — all I/O mocked."""

from __future__ import annotations

import struct
from unittest.mock import MagicMock, patch

import numpy as np

from troko_agent.config import Settings


def _make_settings(tmp_path) -> Settings:
    return Settings(
        _env_file=None,
        gemini_api_key="fake",
        piper_model=tmp_path / "fake.onnx",
        mcp_server_venv=tmp_path / "python",
        mcp_server_cwd=tmp_path,
        mcp_server_src=tmp_path / "src",
    )


# ── speak_sentences / _speak_one ───────────────────────────────────────


class TestSpeakSentences:
    @patch("troko_agent.audio.PiperVoice")
    @patch("troko_agent.audio.WhisperModel")
    def test_splits_on_sentence_boundaries(
        self, mock_whisper_cls, mock_piper_cls, tmp_path
    ) -> None:
        mock_piper_cls.load.return_value = MagicMock()
        pipeline = self._build(tmp_path)

        with patch.object(pipeline, "_speak_one") as mock_speak:
            pipeline.speak_sentences("Primera oración. Segunda oración.")
            assert mock_speak.call_count == 2
            mock_speak.assert_any_call("Primera oración.")
            mock_speak.assert_any_call("Segunda oración.")

    @patch("troko_agent.audio.PiperVoice")
    @patch("troko_agent.audio.WhisperModel")
    def test_strips_markdown(self, mock_whisper_cls, mock_piper_cls, tmp_path) -> None:
        mock_piper_cls.load.return_value = MagicMock()
        pipeline = self._build(tmp_path)

        with patch.object(pipeline, "_speak_one") as mock_speak:
            pipeline.speak_sentences("**Hola** # mundo")
            mock_speak.assert_called_once_with("Hola  mundo")

    @patch("troko_agent.audio.PiperVoice")
    @patch("troko_agent.audio.WhisperModel")
    def test_skips_empty_text(self, mock_whisper_cls, mock_piper_cls, tmp_path) -> None:
        mock_piper_cls.load.return_value = MagicMock()
        pipeline = self._build(tmp_path)

        with patch.object(pipeline, "_speak_one") as mock_speak:
            pipeline.speak_sentences("")
            mock_speak.assert_not_called()

    @patch("troko_agent.audio.PiperVoice")
    @patch("troko_agent.audio.WhisperModel")
    def test_skips_whitespace_only(self, mock_whisper_cls, mock_piper_cls, tmp_path) -> None:
        mock_piper_cls.load.return_value = MagicMock()
        pipeline = self._build(tmp_path)

        with patch.object(pipeline, "_speak_one") as mock_speak:
            pipeline.speak_sentences("   ***   ")
            mock_speak.assert_not_called()

    @patch("troko_agent.audio.PiperVoice")
    @patch("troko_agent.audio.WhisperModel")
    def test_handles_exclamation_and_question(
        self, mock_whisper_cls, mock_piper_cls, tmp_path
    ) -> None:
        mock_piper_cls.load.return_value = MagicMock()
        pipeline = self._build(tmp_path)

        with patch.object(pipeline, "_speak_one") as mock_speak:
            pipeline.speak_sentences("¡Hola! ¿Cómo estás? Bien.")
            assert mock_speak.call_count == 3

    @staticmethod
    def _build(tmp_path):
        from troko_agent.audio import AudioPipeline

        return AudioPipeline(_make_settings(tmp_path))


# ── _speak_one ─────────────────────────────────────────────────────────


class TestSpeakOne:
    @patch("troko_agent.audio.subprocess")
    @patch("troko_agent.audio.PiperVoice")
    @patch("troko_agent.audio.WhisperModel")
    def test_calls_pw_play(
        self, mock_whisper_cls, mock_piper_cls, mock_subprocess, tmp_path
    ) -> None:
        def _fake_synth(text, wav_file):
            wav_file.setnchannels(1)
            wav_file.setsampwidth(2)
            wav_file.setframerate(22050)
            wav_file.writeframes(struct.pack("<h", 0))

        mock_voice = MagicMock()
        mock_voice.synthesize_wav = _fake_synth
        mock_voice.config = MagicMock()
        mock_piper_cls.load.return_value = mock_voice

        from troko_agent.audio import AudioPipeline

        pipeline = AudioPipeline(_make_settings(tmp_path))
        pipeline._speak_one("Prueba")

        mock_subprocess.run.assert_called_once()
        call_args = mock_subprocess.run.call_args
        assert call_args[0][0] == ["pw-play", "-"]
        assert "input" in call_args[1]


# ── transcribe ─────────────────────────────────────────────────────────


class TestTranscribe:
    @patch("troko_agent.audio.PiperVoice")
    @patch("troko_agent.audio.WhisperModel")
    def test_joins_segments(self, mock_whisper_cls, mock_piper_cls, tmp_path) -> None:
        mock_piper_cls.load.return_value = MagicMock()
        from troko_agent.audio import AudioPipeline

        seg1 = MagicMock()
        seg1.text = " Hola "
        seg2 = MagicMock()
        seg2.text = " mundo "

        mock_whisper = MagicMock()
        mock_whisper.transcribe.return_value = ([seg1, seg2], None)
        mock_whisper_cls.return_value = mock_whisper

        pipeline = AudioPipeline(_make_settings(tmp_path))
        result = pipeline.transcribe(np.zeros(16000, dtype="float32"))
        assert result == "Hola mundo"
        mock_whisper.transcribe.assert_called_once()

    @patch("troko_agent.audio.PiperVoice")
    @patch("troko_agent.audio.WhisperModel")
    def test_passes_initial_prompt_and_language(
        self, mock_whisper_cls, mock_piper_cls, tmp_path
    ) -> None:
        mock_piper_cls.load.return_value = MagicMock()
        from troko_agent.audio import AudioPipeline

        mock_whisper = MagicMock()
        mock_whisper.transcribe.return_value = ([], None)
        mock_whisper_cls.return_value = mock_whisper

        settings = _make_settings(tmp_path)
        pipeline = AudioPipeline(settings)
        pipeline.transcribe(np.zeros(16000, dtype="float32"))

        kwargs = mock_whisper.transcribe.call_args.kwargs
        assert kwargs["language"] == "es"
        assert kwargs["initial_prompt"] == settings.whisper_initial_prompt
        assert "Troko" in kwargs["initial_prompt"]


# ── record_turn ────────────────────────────────────────────────────────


class TestRecordTurn:
    @patch("troko_agent.audio.sd.InputStream")
    @patch("troko_agent.audio.PiperVoice")
    @patch("troko_agent.audio.WhisperModel")
    def test_captures_speech_then_stops_on_silence(
        self, mock_whisper_cls, mock_piper_cls, mock_input_stream, tmp_path
    ) -> None:
        mock_piper_cls.load.return_value = MagicMock()
        from troko_agent.audio import AudioPipeline

        settings = _make_settings(tmp_path)
        settings.silence_seconds = 0.2
        block_size = int(settings.sample_rate * settings.block_duration)

        loud = np.full((block_size, 1), 0.1, dtype="float32")
        silent = np.zeros((block_size, 1), dtype="float32")

        stream_mock = MagicMock()
        stream_mock.read.side_effect = [
            (loud, False),
            (silent, False),
            (silent, False),
        ]
        mock_input_stream.return_value.__enter__.return_value = stream_mock

        pipeline = AudioPipeline(settings)
        audio = pipeline.record_turn()
        assert audio.dtype == np.float32
        assert audio.size == 3 * block_size
