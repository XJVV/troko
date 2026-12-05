"""Half-duplex & WebSocket-ready audio pipeline: Whisper STT + Piper TTS."""

from __future__ import annotations

import io
import re
import subprocess
import threading
import time
import wave
from typing import TYPE_CHECKING

import numpy as np
from faster_whisper import WhisperModel
from piper.voice import PiperVoice

from troko_agent.gateway.protocol import AUDIO_SAMPLE_RATE

if TYPE_CHECKING:
    from troko_agent.config import Settings

_WHISPER_HALLUCINATIONS = frozenset(
    {
        "user didn't respond yet.",
        "user didn't respond yet",
        "subtítulos realizados por la comunidad de amara.org",
        "subtitulos realizados por la comunidad de amara.org",
        "subtítulos por la comunidad de amara.org",
        "gracias por ver el video.",
        "gracias por ver el vídeo.",
        "suscríbete al canal.",
        "...",
        ".",
    }
)


def _get_sounddevice():
    """Import the audio backend only when microphone capture is requested."""
    import sounddevice

    return sounddevice


def is_whisper_hallucination(text: str) -> bool:
    """True when Whisper output is empty, punctuation-only, or a known silence phantom."""
    cleaned = text.strip()
    if not cleaned:
        return True
    if not re.search(r"[A-Za-z0-9ÁÉÍÓÚáéíóúÑñÜü]", cleaned):
        return True
    return cleaned.casefold() in _WHISPER_HALLUCINATIONS


def resample_pcm_int16(pcm_bytes: bytes, src_rate: int, dst_rate: int = AUDIO_SAMPLE_RATE) -> bytes:
    """Resample mono int16 LE PCM from *src_rate* to *dst_rate* using linear interpolation."""
    if not pcm_bytes or src_rate <= 0 or src_rate == dst_rate:
        return pcm_bytes
    samples = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float32)
    if samples.size == 0:
        return b""
    target_len = max(1, int(round(samples.size * dst_rate / src_rate)))
    x_old = np.linspace(0.0, 1.0, num=samples.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=target_len, endpoint=False)
    resampled = np.interp(x_new, x_old, samples)
    clipped = np.clip(np.rint(resampled), -32768, 32767).astype("<i2")
    return clipped.tobytes()


class AudioPipeline:
    """Manages PipeWire microphone capture, Whisper STT, and Piper TTS."""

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
        """Block until the user speaks and falls silent, or idle timeout expires.

        Returns raw float32 audio at 16 kHz, or an empty array on silence timeout.
        """
        block_size = int(self._s.sample_rate * self._s.block_duration)
        audio_chunks: list[np.ndarray] = []
        speaking = False
        speech_blocks = 0
        silence_acc = 0.0
        start = time.time()
        listen_timeout = self._s.listen_timeout_seconds
        min_blocks = max(1, int(round(self._s.min_speech_seconds / self._s.block_duration)))

        print("\n🎙️  Escuchando...")
        with _get_sounddevice().InputStream(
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
                    speech_blocks += 1
                    silence_acc = 0.0
                    audio_chunks.append(chunk)
                elif speaking:
                    audio_chunks.append(chunk)
                    silence_acc += self._s.block_duration
                    if silence_acc >= self._s.silence_seconds:
                        break
                elif listen_timeout > 0 and (time.time() - start > listen_timeout):
                    return np.array([], dtype="float32")

                if speaking and (time.time() - start > self._s.max_record_seconds):
                    break

        if not audio_chunks or speech_blocks < min_blocks:
            return np.array([], dtype="float32")
        return np.concatenate(audio_chunks)

    # ── transcription ───────────────────────────────────────────────────

    def transcribe(self, audio: np.ndarray) -> str:
        """Transcribe *audio* to Spanish text via faster-whisper, filtering silence phantoms."""
        if audio.size == 0:
            return ""
        segments, _ = self._whisper.transcribe(
            audio,
            language="es",
            vad_filter=True,
            initial_prompt=self._s.whisper_initial_prompt or None,
        )
        kept: list[str] = []
        for seg in segments:
            no_speech = getattr(seg, "no_speech_prob", 0.0)
            if isinstance(no_speech, (int, float)) and no_speech > 0.85:
                continue
            text = (getattr(seg, "text", "") or "").strip()
            if text:
                kept.append(text)
        joined = " ".join(kept).strip()
        return "" if is_whisper_hallucination(joined) else joined

    # ── speech synthesis ────────────────────────────────────────────────

    @staticmethod
    def _clean_for_speech(text: str) -> str:
        return text.replace("*", "").replace("#", "").replace("`", "").strip()

    def synthesize_pcm_16k(self, text: str) -> bytes:
        """Synthesize *text* into 16 kHz mono int16 LE PCM bytes (for WebSocket streaming)."""
        clean = self._clean_for_speech(text)
        if not clean:
            return b""
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            self._voice.synthesize_wav(clean, wf)
        buf.seek(0)
        with wave.open(buf, "rb") as wf:
            src_rate = wf.getframerate()
            pcm_bytes = wf.readframes(wf.getnframes())
        return resample_pcm_int16(pcm_bytes, src_rate, AUDIO_SAMPLE_RATE)

    def speak_sentences(
        self,
        text: str,
        *,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Strip markdown, split on sentence boundaries, and play each one."""
        clean = self._clean_for_speech(text)
        if not clean:
            return
        sentences = re.split(r"(?<=[.!?])\s+", clean)
        for sentence in sentences:
            if cancel_event is not None and cancel_event.is_set():
                break
            stripped = sentence.strip()
            if stripped:
                if cancel_event is not None:
                    self._speak_one_cancellable(stripped, cancel_event)
                else:
                    self._speak_one(stripped)

    def _speak_one(self, sentence: str) -> None:
        """Synthesize *sentence* to WAV in RAM and pipe to ``pw-play``."""
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            self._voice.synthesize_wav(sentence, wf)
        subprocess.run(["pw-play", "-"], input=buf.getvalue(), check=True)

    def _speak_one_cancellable(self, sentence: str, cancel_event: threading.Event) -> None:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            self._voice.synthesize_wav(sentence, wf)
        proc = subprocess.Popen(
            ["pw-play", "-"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        assert proc.stdin is not None
        try:
            proc.stdin.write(buf.getvalue())
            proc.stdin.close()
        except BrokenPipeError:
            pass
        while proc.poll() is None:
            if cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                return
            time.sleep(0.03)
