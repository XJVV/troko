import io
import os
import re
import subprocess
import time
import wave
import numpy as np
import sounddevice as sd
from dotenv import load_dotenv
from faster_whisper import WhisperModel
from google import genai
from google.genai import types
from piper.voice import PiperVoice

load_dotenv()

# --- Configuración de baja latencia ---
SAMPLE_RATE = 16000
BLOCK_DURATION = 0.1
SILENCE_THRESHOLD = 0.018
SILENCE_SECONDS = 1.1
MAX_SECONDS = 15

MODEL_VOICE_PATH = os.getenv("PIPER_MODEL", "models/piper/es_ES-davefx-medium.onnx")
LENGTH_SCALE = float(os.getenv("PIPER_LENGTH_SCALE", "0.88"))

print("1/3 Cargando Piper en RAM...")
voice = PiperVoice.load(MODEL_VOICE_PATH)
voice.config.length_scale = LENGTH_SCALE

print("2/3 Cargando Whisper (base, CPU int8)...")
whisper = WhisperModel("base", device="cpu", compute_type="int8")

print("3/3 Conectando con Gemini...")
client = genai.Client(
    api_key=os.environ["GEMINI_API_KEY"],
    http_options=types.HttpOptions(timeout=20000, retry_options=types.HttpRetryOptions(attempts=1)),
)

def get_tasks_today() -> str:
    """Consulta las tareas pendientes de hoy en VitaOS."""
    return "Tienes pendiente: práctica de Álgebra superior, repasar Mandarín y entreno de voleibol."

chat = client.chats.create(
    model="gemini-3.5-flash",
    config=types.GenerateContentConfig(
        tools=[get_tasks_today],
        thinking_config=types.ThinkingConfig(thinking_budget=0),
        system_instruction=(
            "Eres Troko, asistente personal de voz de Julio en Fedora Linux. "
            "Responde de forma natural, directa y muy breve en español (1 a 3 oraciones). "
            "NUNCA uses asteriscos, listas ni formato Markdown."
        ),
    ),
)

def grabar_turno() -> np.ndarray:
    block_size = int(SAMPLE_RATE * BLOCK_DURATION)
    audio_chunks = []
    hablando = False
    silencio_acumulado = 0.0
    inicio = time.time()

    print("\n🎙️ Escuchando...")
    with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32", blocksize=block_size) as stream:
        while True:
            data, _ = stream.read(block_size)
            chunk = data[:, 0]
            volumen = float(np.sqrt(np.mean(chunk ** 2)))

            if volumen > SILENCE_THRESHOLD:
                if not hablando:
                    print("🗣️ Capturando voz...")
                    hablando = True
                silencio_acumulado = 0.0
                audio_chunks.append(chunk)
            elif hablando:
                audio_chunks.append(chunk)
                silencio_acumulado += BLOCK_DURATION
                if silencio_acumulado >= SILENCE_SECONDS:
                    break

            if hablando and (time.time() - inicio > MAX_SECONDS):
                break

    return np.concatenate(audio_chunks) if audio_chunks else np.array([], dtype="float32")

def hablar(texto: str):
    """Sintetiza un WAV en memoria RAM usando PiperVoice.synthesize_wav y lo reproduce por PipeWire."""
    limpio = texto.replace("*", "").replace("#", "").strip()
    if not limpio:
        return

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav_file:
        voice.synthesize_wav(limpio, wav_file)

    subprocess.run(["pw-play", "-"], input=buf.getvalue(), check=True)

# --- Bucle principal ---
hablar("Listo Julio, ¿qué necesitas?")

try:
    while True:
        audio = grabar_turno()
        if audio.size == 0:
            continue

        t0 = time.time()
        segments, _ = whisper.transcribe(audio, language="es", vad_filter=True)
        usuario_texto = " ".join(s.text.strip() for s in segments).strip()

        if not usuario_texto:
            continue

        print(f"Tú ({time.time() - t0:.1f}s STT): {usuario_texto}")

        if any(p in usuario_texto.lower() for p in ["adiós", "adios", "detente", "apágate", "salir"]):
            hablar("Hasta luego Julio.")
            break

        t1 = time.time()
        buffer_oracion = ""
        print("Troko: ", end="", flush=True)

        try:
            for chunk in chat.send_message_stream(usuario_texto):
                if not chunk.text:
                    continue
                print(chunk.text, end="", flush=True)
                buffer_oracion += chunk.text

                oraciones = re.split(r'(?<=[.!?])\s+', buffer_oracion)
                if len(oraciones) > 1:
                    for oracion in oraciones[:-1]:
                        hablar(oracion)
                    buffer_oracion = oraciones[-1]

            if buffer_oracion.strip():
                hablar(buffer_oracion)
            print(f" ({time.time() - t1:.1f}s total)")

        except Exception as e:
            print(f"\n[Aviso API]: {e}")
            hablar("La conexión con Gemini tardó demasiado, repite por favor.")

except KeyboardInterrupt:
    print("\nConversación finalizada.")
