"""Unit tests for troko_agent.audio.pipeline — all I/O mocked."""

from __future__ import annotations

import struct
import threading
from unittest.mock import MagicMock, patch

import numpy as np
from troko_agent.audio.pipeline import is_whisper_hallucination, resample_pcm_int16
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


def _fake_wav_synth(rate: int = 22050, samples: int = 2205):
    def _synth(text, wav_file):
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(rate)
        wav_file.writeframes(struct.pack(f"<{samples}h", *([1000] * samples)))

    return _synth


# ── speak_sentences / _speak_one ───────────────────────────────────────


class TestSpeakSentences:
    @patch("troko_agent.audio.pipeline.PiperVoice")
    @patch("troko_agent.audio.pipeline.WhisperModel")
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

    @patch("troko_agent.audio.pipeline.PiperVoice")
    @patch("troko_agent.audio.pipeline.WhisperModel")
    def test_strips_markdown(self, mock_whisper_cls, mock_piper_cls, tmp_path) -> None:
        mock_piper_cls.load.return_value = MagicMock()
        pipeline = self._build(tmp_path)

        with patch.object(pipeline, "_speak_one") as mock_speak:
            pipeline.speak_sentences("**Hola** # `mundo`")
            mock_speak.assert_called_once_with("Hola  mundo")

    @patch("troko_agent.audio.pipeline.PiperVoice")
    @patch("troko_agent.audio.pipeline.WhisperModel")
    def test_skips_empty_text(self, mock_whisper_cls, mock_piper_cls, tmp_path) -> None:
        mock_piper_cls.load.return_value = MagicMock()
        pipeline = self._build(tmp_path)

        with patch.object(pipeline, "_speak_one") as mock_speak:
            pipeline.speak_sentences("")
            mock_speak.assert_not_called()

    @patch("troko_agent.audio.pipeline.PiperVoice")
    @patch("troko_agent.audio.pipeline.WhisperModel")
    def test_skips_whitespace_only(self, mock_whisper_cls, mock_piper_cls, tmp_path) -> None:
        mock_piper_cls.load.return_value = MagicMock()
        pipeline = self._build(tmp_path)

        with patch.object(pipeline, "_speak_one") as mock_speak:
            pipeline.speak_sentences("   ***   ")
            mock_speak.assert_not_called()

    @patch("troko_agent.audio.pipeline.PiperVoice")
    @patch("troko_agent.audio.pipeline.WhisperModel")
    def test_handles_exclamation_and_question(
        self, mock_whisper_cls, mock_piper_cls, tmp_path
    ) -> None:
        mock_piper_cls.load.return_value = MagicMock()
        pipeline = self._build(tmp_path)

        with patch.object(pipeline, "_speak_one") as mock_speak:
            pipeline.speak_sentences("¡Hola! ¿Cómo estás? Bien.")
            assert mock_speak.call_count == 3

    @patch("troko_agent.audio.pipeline.PiperVoice")
    @patch("troko_agent.audio.pipeline.WhisperModel")
    def test_barge_in_cancel_stops_remaining_sentences(
        self, mock_whisper_cls, mock_piper_cls, tmp_path
    ) -> None:
        mock_piper_cls.load.return_value = MagicMock()
        pipeline = self._build(tmp_path)
        cancel = threading.Event()
        cancel.set()

        with patch.object(pipeline, "_speak_one_cancellable") as mock_cancellable:
            pipeline.speak_sentences("Uno. Dos.", cancel_event=cancel)
            mock_cancellable.assert_not_called()

    @staticmethod
    def _build(tmp_path):
        from troko_agent.audio.pipeline import AudioPipeline

        return AudioPipeline(_make_settings(tmp_path))


# ── _speak_one & PCM 16k resampling ────────────────────────────────────


class TestSpeakAndResample:
    @patch("troko_agent.audio.pipeline.subprocess")
    @patch("troko_agent.audio.pipeline.PiperVoice")
    @patch("troko_agent.audio.pipeline.WhisperModel")
    def test_calls_pw_play(
        self, mock_whisper_cls, mock_piper_cls, mock_subprocess, tmp_path
    ) -> None:
        mock_voice = MagicMock()
        mock_voice.synthesize_wav = _fake_wav_synth(22050, 10)
        mock_voice.config = MagicMock()
        mock_piper_cls.load.return_value = mock_voice

        from troko_agent.audio.pipeline import AudioPipeline

        pipeline = AudioPipeline(_make_settings(tmp_path))
        pipeline._speak_one("Prueba")

        mock_subprocess.run.assert_called_once()
        call_args = mock_subprocess.run.call_args
        assert call_args[0][0] == ["pw-play", "-"]
        assert "input" in call_args[1]

    @patch("troko_agent.audio.pipeline.PiperVoice")
    @patch("troko_agent.audio.pipeline.WhisperModel")
    def test_synthesize_pcm_16k_resamples_piper_output(
        self, mock_whisper_cls, mock_piper_cls, tmp_path
    ) -> None:
        mock_voice = MagicMock()
        # 0.1s at 22050 Hz -> ~1600 samples at 16000 Hz (3200 bytes int16 LE).
        mock_voice.synthesize_wav = _fake_wav_synth(22050, 2205)
        mock_voice.config = MagicMock()
        mock_piper_cls.load.return_value = mock_voice

        from troko_agent.audio.pipeline import AudioPipeline

        pipeline = AudioPipeline(_make_settings(tmp_path))
        pcm = pipeline.synthesize_pcm_16k("**Hola** mundo")

        assert len(pcm) == 1600 * 2
        assert resample_pcm_int16(b"", 22050) == b""


# ── transcribe & silence guards ────────────────────────────────────────


class TestTranscribe:
    @patch("troko_agent.audio.pipeline.PiperVoice")
    @patch("troko_agent.audio.pipeline.WhisperModel")
    def test_joins_segments(self, mock_whisper_cls, mock_piper_cls, tmp_path) -> None:
        mock_piper_cls.load.return_value = MagicMock()
        from troko_agent.audio.pipeline import AudioPipeline

        seg1 = MagicMock(text=" Hola ", no_speech_prob=0.1)
        seg2 = MagicMock(text=" mundo ", no_speech_prob=0.1)

        mock_whisper = MagicMock()
        mock_whisper.transcribe.return_value = ([seg1, seg2], None)
        mock_whisper_cls.return_value = mock_whisper

        pipeline = AudioPipeline(_make_settings(tmp_path))
        result = pipeline.transcribe(np.zeros(16000, dtype="float32"))
        assert result == "Hola mundo"
        mock_whisper.transcribe.assert_called_once()

    @patch("troko_agent.audio.pipeline.PiperVoice")
    @patch("troko_agent.audio.pipeline.WhisperModel")
    def test_passes_initial_prompt_and_language(
        self, mock_whisper_cls, mock_piper_cls, tmp_path
    ) -> None:
        mock_piper_cls.load.return_value = MagicMock()
        from troko_agent.audio.pipeline import AudioPipeline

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

    @patch("troko_agent.audio.pipeline.PiperVoice")
    @patch("troko_agent.audio.pipeline.WhisperModel")
    def test_filters_whisper_no_speech_and_silence_hallucinations(
        self, mock_whisper_cls, mock_piper_cls, tmp_path
    ) -> None:
        mock_piper_cls.load.return_value = MagicMock()
        from troko_agent.audio.pipeline import AudioPipeline

        mock_whisper = MagicMock()
        mock_whisper.transcribe.return_value = (
            [MagicMock(text="User didn't respond yet.", no_speech_prob=0.2)],
            None,
        )
        mock_whisper_cls.return_value = mock_whisper

        pipeline = AudioPipeline(_make_settings(tmp_path))
        assert pipeline.transcribe(np.zeros(16000, dtype="float32")) == ""
        assert pipeline.transcribe(np.array([], dtype="float32")) == ""

        mock_whisper.transcribe.return_value = (
            [MagicMock(text="Hola", no_speech_prob=0.95)],
            None,
        )
        assert pipeline.transcribe(np.zeros(16000, dtype="float32")) == ""
        assert is_whisper_hallucination("Subtítulos realizados por la comunidad de Amara.org")
        assert is_whisper_hallucination("...")


# ── record_turn ────────────────────────────────────────────────────────


class TestRecordTurn:
    @patch("troko_agent.audio.pipeline._get_sounddevice")
    @patch("troko_agent.audio.pipeline.PiperVoice")
    @patch("troko_agent.audio.pipeline.WhisperModel")
    def test_captures_speech_then_stops_on_silence(
        self, mock_whisper_cls, mock_piper_cls, mock_input_stream, tmp_path
    ) -> None:
        mock_piper_cls.load.return_value = MagicMock()
        from troko_agent.audio.pipeline import AudioPipeline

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
        mock_input_stream.return_value.InputStream.return_value.__enter__.return_value = stream_mock

        pipeline = AudioPipeline(settings)
        audio = pipeline.record_turn()
        assert audio.dtype == np.float32
        assert audio.size == 3 * block_size

    @patch("troko_agent.audio.pipeline.time.time")
    @patch("troko_agent.audio.pipeline._get_sounddevice")
    @patch("troko_agent.audio.pipeline.PiperVoice")
    @patch("troko_agent.audio.pipeline.WhisperModel")
    def test_idle_listen_timeout_returns_empty_array(
        self, mock_whisper_cls, mock_piper_cls, mock_input_stream, mock_time, tmp_path
    ) -> None:
        mock_piper_cls.load.return_value = MagicMock()
        from troko_agent.audio.pipeline import AudioPipeline

        settings = _make_settings(tmp_path)
        settings.listen_timeout_seconds = 2.0
        block_size = int(settings.sample_rate * settings.block_duration)
        silent = np.zeros((block_size, 1), dtype="float32")

        stream_mock = MagicMock()
        stream_mock.read.return_value = (silent, False)
        mock_input_stream.return_value.InputStream.return_value.__enter__.return_value = stream_mock
        mock_time.side_effect = [100.0, 100.5, 102.5]

        pipeline = AudioPipeline(settings)
        audio = pipeline.record_turn()
        assert audio.size == 0
