# Estado de Preparación — Fase 2 (`troko-agent`)

**Fecha de validación:** 21 de noviembre de 2026  
**Estado:** Prototipo conversacional en vivo validado y operativo en baja latencia (`troko-agent/chat_voz_rapido.py`).

## 1. Hallazgos críticos de infraestructura (Fedora Linux)
* **Aislamiento Flatpak:** Antigravity y VS Code corren en sandbox Flatpak (`sh-5.3`), bloqueando el socket `/run/user/1000/pipewire-0`. Todo lo relacionado con micrófono y audio debe ejecutarse en la **terminal nativa de Fedora** (`xjx@XJV`) o como servicio de usuario `systemd`.
* **Versión de Python:** Fedora nativo usa Python 3.15, para el cual `onnxruntime` aún no publica wheels. El entorno `troko-agent/.venv` fue creado explícitamente con **Python 3.12** (`python3.12 -m venv .venv`, con `gcc-c++` instalado para compilar `piper1-gpl`).

## 2. Stack validado en `chat_voz_rapido.py`
* **STT (Micrófono → Texto):** `sounddevice` (16 kHz, mono, `float32`, umbral de silencio `0.018`, pausa `1.1s`) + `faster-whisper` (`base`, `device="cpu"`, `compute_type="int8"`, `vad_filter=True`). Latencia promedio: **~1.4 s**.
* **LLM (Cerebro):** SDK `google-genai` con `gemini-3.5-flash`, `thinking_budget=0` para respuesta inmediata, `HttpOptions(timeout=20000, retry_options=HttpRetryOptions(attempts=1))` para evitar bloqueos largos ante picos `503` o `ReadTimeout`, y streaming con `chat.send_message_stream()`.
* **TTS (Texto → Voz):** `piper1-gpl` (`OHF-Voice/piper1-gpl`) cargado una sola vez en RAM con `PiperVoice.load("models/piper/es_ES-davefx-medium.onnx")` (`length_scale=0.88`). La síntesis se realiza en memoria (`io.BytesIO` + `voice.synthesize_wav()`) y se envía por tubería a `pw-play -` oración por oración.

## 3. Pendiente para la Fase 2 formal
1. Reemplazar las herramientas dummy de `chat_voz_rapido.py` por una sesión cliente MCP (`mcp.client.stdio`) conectada a `../mcp-vitaos` para exponer las 8 herramientas reales de VitaOS.
2. Implementar el flujo de confirmación verbal antes de ejecutar `confirm_study_record` / `discard_study_record`.
3. Modularizar el prototipo en paquetes limpios dentro de `troko-agent/src/`.

## 4. Trampas conocidas y restricciones de diseño para la Fase 2
* **Dependencias RPM en Fedora:** Además de `python3.12`, `python3.12-devel` y `gcc-c++`, el sistema requiere `portaudio-devel` para que `sounddevice` funcione.
* **Control de turno Half-Duplex (sin eco):** El bucle actual (`grabar_turno()` -> `whisper` -> `gemini` -> `hablar()` bloqueante) evita que el micrófono capture la propia voz de Troko por los altavoces. Mantener este bloqueo síncrono durante la reproducción de `pw-play` (no usar captura asíncrona en paralelo sin cancelación de eco AEC).
* **Puente `mcp` (`stdio`) -> `google-genai`:** El paquete `mcp` (`pip install mcp`) debe instalarse en `troko-agent/.venv`. Al conectar por `stdio_client` con `../mcp-vitaos/.venv/bin/python`, las herramientas MCP deben mapearse a `types.FunctionDeclaration` para `google-genai`, y el streaming debe interceptar `function_calls` antes de pasar texto a Piper.
* **Dependencia de Obsidian activo:** `mcp-vitaos` requiere que Obsidian esté abierto con el plugin *Local REST API* escuchando (HTTPS local con verificación SSL desactivada según `01_mcp_vitaos.md`). Si Obsidian está cerrado al invocar una herramienta, el agente debe capturar el error de conexión y notificarlo por voz sin cerrar el bucle.

## 5. Puente MCP validado (`test_mcp_bridge.py`)
* **SDK instalado:** `mcp` v2.3.0 instalado en `troko-agent/.venv` (Python 3.12).
* **Invocación probada por `stdio_client`:**
  * `command`: `../mcp-vitaos/.venv/bin/python`
  * `args`: `["-m", "mcp_vitaos.server"]`
  * `cwd`: `../mcp-vitaos`
  * `env`: copia del entorno con `PYTHONPATH="../mcp-vitaos/src"`.
* **Resultado:** Conexión inicializada con éxito y listado verificado de las 8 herramientas reales de `mcp-vitaos`.
