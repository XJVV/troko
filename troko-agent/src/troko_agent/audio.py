"""Half-duplex audio pipeline: record → transcribe → synthesize → play."""

from __future__ import annotations

import io
import re
import subprocess
import time
import wave
from typing import TYPE_CHECKING

import numpy as np
import sounddevice as sd
from faster_whisper import WhisperModel
from piper.voice import PiperVoice

if TYPE_CHECKING:
    from troko_agent.config import Settings


class AudioPipeline:
    """Manages microphone capture (PipeWire), Whisper STT, and Piper TTS."""

    def __init__(self, settings: Settings) -> None:
        self._s = settings
        self._whisper = WhisperModel(
            settings.whisper_model,
            device=settings.whisper_device,
            compute_type=settings.whisper_compute_type,
        )
        self._voice = PiperVoice.load(str(settings.piper_model))
        self._voice.config.length_scale = settings.piper_length_scale

    # ── recording ───────────────────────────────────────────────────────

    def record_turn(self) -> np.ndarray:
        """Block until the user speaks and falls silent.

        Returns raw float32 audio at 16 kHz, or an empty array if nothing
        was captured.
        """
        block_size = int(self._s.sample_rate * self._s.block_duration)
        audio_chunks: list[np.ndarray] = []
        speaking = False
        silence_acc = 0.0
        start = time.time()

        print("\n🎙️  Escuchando...")
        with sd.InputStream(
            samplerate=self._s.sample_rate,
            channels=1,
            dtype="float32",
            blocksize=block_size,
        ) as stream:
            while True:
                data, _ = stream.read(block_size)
                chunk = data[:, 0]
                volume = float(np.sqrt(np.mean(chunk**2)))

                if volume > self._s.silence_threshold:
                    if not speaking:
                        print("🗣️  Capturando voz...")
                        speaking = True
                    silence_acc = 0.0
                    audio_chunks.append(chunk)
                elif speaking:
                    audio_chunks.append(chunk)
                    silence_acc += self._s.block_duration
                    if silence_acc >= self._s.silence_seconds:
                        break

                if speaking and (time.time() - start > self._s.max_record_seconds):
                    break

        return np.concatenate(audio_chunks) if audio_chunks else np.array([], dtype="float32")

    # ── transcription ───────────────────────────────────────────────────

    def transcribe(self, audio: np.ndarray) -> str:
        """Transcribe *audio* to Spanish text via faster-whisper (CPU int8)."""
        segments, _ = self._whisper.transcribe(
            audio,
            language="es",
            vad_filter=True,
            initial_prompt=self._s.whisper_initial_prompt or None,
        )
        return " ".join(s.text.strip() for s in segments).strip()

    # ── speech synthesis ────────────────────────────────────────────────

    def speak_sentences(self, text: str) -> None:
        """Strip markdown, split on sentence boundaries, and play each one."""
        clean = text.replace("*", "").replace("#", "").strip()
        if not clean:
            return
        sentences = re.split(r"(?<=[.!?])\s+", clean)
        for sentence in sentences:
            if sentence.strip():
                self._speak_one(sentence.strip())

    def _speak_one(self, sentence: str) -> None:
        """Synthesize *sentence* to WAV in RAM and pipe to ``pw-play``."""
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            self._voice.synthesize_wav(sentence, wf)
        subprocess.run(["pw-play", "-"], input=buf.getvalue(), check=True)
