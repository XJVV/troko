"""Decoupled local audio pipeline (Whisper STT + Piper TTS + 16kHz PCM resampling)."""

from troko_agent.audio.pipeline import AudioPipeline, is_whisper_hallucination

__all__ = ["AudioPipeline", "is_whisper_hallucination"]
