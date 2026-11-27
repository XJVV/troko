# Troko Voice Agent — Fase 2

*   **Author:** Jvaldes
*   **Status:** Draft
*   **Date:** 2026-11-27
*   **Prerequisite:** [01_mcp_vitaos.md](./01_mcp_vitaos.md) (Fase 1 — MCP VitaOS server operativo)
*   **Prototipo base:** [`troko-agent/chat_voz_rapido.py`](../../troko-agent/chat_voz_rapido.py)
*   **Validación de infraestructura:** [`troko-agent/ESTADO_FASE2.md`](../../troko-agent/ESTADO_FASE2.md)

--------------------------------------------------------------------------------

## Overview

Troko Voice Agent is a local, half-duplex voice assistant that runs on the same
Fedora Linux machine as VitaOS. It captures the user's speech via PipeWire,
transcribes it locally with `faster-whisper`, sends the text to Gemini
(`gemini-3.5-flash`) with live tool definitions dynamically mapped from the
MCP VitaOS server's 8 real tools, executes tool calls against VitaOS via the
MCP `stdio_client` bridge, and speaks the response back sentence-by-sentence
through Piper TTS piped to `pw-play`.

The agent enforces the `_elephant` confirmation rules: when Gemini invokes
`save_study_record`, Troko reads the returned draft aloud and waits for verbal
confirmation before calling `confirm_study_record` (or `discard_study_record`
if the user rejects it).

This is Phase 2 of the Troko + VitaOS roadmap. Phase 1 (the MCP server) is a
prerequisite. Phase 3 (ESP32-S3 hardware) is a future extension that will
connect to this agent over the network.

## The Problem

Phase 1 gave VitaOS a programmatic interface (MCP tools), but the user still
needs a GUI client — Antigravity or a terminal — to call those tools. The
original motivation for Troko is **hands-free, voice-first interaction**: ask
"¿qué tengo pendiente hoy?" while cooking, or dictate a study record after a
session without opening a laptop.

The prototype `chat_voz_rapido.py` proved the full audio pipeline works with
sub-2-second latency, but it uses a hardcoded dummy tool (`get_tasks_today`
returning a static string). The gap is:

1.  **No real VitaOS integration.** The dummy tool doesn't touch the vault.
2.  **No confirmation gate.** Study records would be written without review.
3.  **Monolithic script.** 148 lines with no tests, no error handling for
    Obsidian downtime, and no separation of concerns.

## Goals

*   **G1:** Connect the voice agent to MCP VitaOS's 8 real tools via
    `mcp.client.stdio.stdio_client`, dynamically mapping them to
    `google.genai.types.FunctionDeclaration` so that adding tools to the MCP
    server automatically exposes them to Gemini without code changes.
*   **G2:** Implement the full Function Calling loop: intercept `function_call`
    parts in the Gemini response, execute the corresponding MCP tool, feed the
    result back to Gemini, and only synthesize speech from the final text
    response.
*   **G3:** Implement verbal confirmation for `save_study_record`: read the
    draft aloud, capture the user's verbal yes/no, then call
    `confirm_study_record` or `discard_study_record`.
*   **G4:** Handle Obsidian-down errors gracefully: catch MCP tool failures and
    report them verbally ("Obsidian no está disponible, no puedo acceder a
    VitaOS") without crashing the agent loop.
*   **G5:** Modularize the codebase into `troko-agent/src/troko_agent/`
    with clear boundaries: `config.py`, `audio.py`, `mcp_bridge.py`,
    `agent.py`, `main.py`.
*   **G6:** Provide pytest unit tests that validate tool mapping, the Function
    Calling loop, and the verbal confirmation flow — all with mocks, no
    microphone or Obsidian required in CI.

## Non-Goals

*   **NG1:** Wake word detection (`openWakeWord`). The agent starts listening
    immediately on launch. Wake word is a future enhancement.
*   **NG2:** Full-duplex or echo cancellation. The half-duplex design
    (microphone off during playback) is intentional and validated.
*   **NG3:** Web UI or HTTP API for the voice agent. It is a terminal process.
*   **NG4:** ESP32 hardware relay. That is Phase 3.
*   **NG5:** Streaming Function Calling. The Gemini SDK's streaming
    (`send_message_stream`) does not currently support intercepting
    `function_call` parts mid-stream with the chat interface. The agent uses
    non-streaming `send_message` for the tool-calling loop and streaming only
    for the final text response.
*   **NG6:** Multi-language support. Spanish only.

## Open Questions

*   **OQ1:** Should the agent support a text-only mode (stdin/stdout instead
    of microphone/speaker) for development and debugging on machines without
    PipeWire? This would allow faster iteration without audio hardware.
*   **OQ2:** `gemini-3.5-flash` with `thinking_budget=0` and `timeout=20s`
    has been validated in the prototype. If Google deprecates the model or
    changes rate limits, should the agent fall back to a local LLM (Ollama)
    automatically, or just report the error?
*   **OQ3:** The MCP `stdio_client` keeps the MCP server subprocess alive for
    the agent's lifetime. If the server crashes mid-session, should the agent
    attempt a reconnect, or terminate and let `systemd` restart it?

## Critical User Journeys (CUJs)

### CUJ 1: Voice query — "¿Qué tengo pendiente hoy?"

*   **Given**: Troko is running. Obsidian is open with Local REST API active.
*   **When**: The user says "¿Qué tengo pendiente hoy?"
*   **Then**:
    1.  `sounddevice` captures audio until 1.1s silence.
    2.  `faster-whisper` transcribes → `"¿Qué tengo pendiente hoy?"`.
    3.  Gemini receives the text, decides to call `get_tasks_today()`.
    4.  The agent intercepts the `function_call`, invokes the MCP tool via
        `session.call_tool("get_tasks_today", {})`.
    5.  The MCP server queries the vault and returns a JSON task list.
    6.  The agent feeds the tool result back to Gemini.
    7.  Gemini generates a natural-language summary: "Hoy tienes pendiente
        la práctica de Álgebra superior y el repaso de Mandarín."
    8.  Piper synthesizes the response sentence-by-sentence → `pw-play`.
*   **Latency budget**: STT ~1.4s + Gemini round-trip ~1.5s + MCP tool ~0.5s
    + Gemini summary ~1.0s + TTS ~0.3s = **~4.7s** end-to-end.

### CUJ 2: Voice capture — "Captura en Inbox: revisar tutorial de Rust"

*   **Given**: Same as CUJ 1.
*   **When**: The user says "Anota en mi inbox que quiero revisar un tutorial
    de Rust que vi hoy."
*   **Then**:
    1.  Transcription → Gemini → `function_call` to `capture_inbox` with
        `title="Revisar tutorial de Rust"`,
        `body="Vi un tutorial interesante hoy"`.
    2.  MCP tool creates `01 Inbox/Inbox - Revisar tutorial de Rust.md`.
    3.  Gemini confirms: "Listo, lo anoté en tu Inbox."
    4.  Piper speaks the confirmation.

### CUJ 3: Study record with verbal confirmation

*   **Given**: Same as CUJ 1. The user just finished studying.
*   **When**: The user says "Registra que estudié Álgebra superior 45 minutos,
    dificultad 6, rendimiento 80, hice ejercicios del capítulo 3."
*   **Then**:
    1.  Gemini → `function_call` to `save_study_record` with extracted params.
    2.  MCP tool writes a draft to `.mcp_staging/` and returns the draft
        content and staging path.
    3.  The agent feeds the result to Gemini, whose system instructions tell
        it to read the draft aloud and ask for confirmation.
    4.  Gemini responds: "Preparé un registro de estudio de Álgebra superior:
        45 minutos, dificultad 6, rendimiento 80, actividad ejercicios del
        capítulo 3. ¿Lo confirmo?"
    5.  Piper speaks this. Then the agent captures the user's response.
    6.  **If "sí" / "confirma" / "guárdalo"**: Gemini calls
        `confirm_study_record(staging_path=...)` → record moves to
        `04 Estudios/`. Troko says "Registro guardado."
    7.  **If "no" / "cancela" / "descártalo"**: Gemini calls
        `discard_study_record(staging_path=...)` → draft deleted.
        Troko says "Registro descartado."

### CUJ 4: Obsidian is closed

*   **Given**: Troko is running but Obsidian is not open.
*   **When**: The user says "¿Qué tengo pendiente?"
*   **Then**:
    1.  Gemini calls `get_tasks_today()`.
    2.  The MCP bridge executes the tool, which fails because the Obsidian
        REST API is unreachable.
    3.  The agent catches the error and feeds it back to Gemini as a tool
        error result.
    4.  Gemini responds: "No puedo acceder a VitaOS porque Obsidian no está
        abierto."
    5.  Piper speaks the error. The agent loop continues — no crash.

### CUJ 5: General conversation (no tools needed)

*   **Given**: Same as CUJ 1.
*   **When**: The user says "¿Qué hora es?" or "Cuéntame un chiste."
*   **Then**: Gemini responds directly without calling any tool. The agent
    detects no `function_call` in the response, synthesizes the text response
    immediately.

--------------------------------------------------------------------------------

## Technical Plan (Architecture)

### System boundary diagram

```text
┌───────────────────────────────────────────────────────────────────────────┐
│                      Fedora Linux — Native Terminal                       │
│                        (Python 3.12 venv)                                 │
│                                                                           │
│  ┌─────────────┐    ┌──────────────┐    ┌────────────────────────────┐    │
│  │  PipeWire    │    │  Troko Agent │    │  MCP VitaOS Server         │    │
│  │  (audio)     │    │              │    │  (Python 3.12, subprocess) │    │
│  │             ◄──┐  │  ┌────────┐  │    │                            │    │
│  │  pw-play ◄──┤  │  │  │ audio  │  │    │  ┌──────────────────────┐  │    │
│  │             │  └──┤  │ .py    │  │    │  │  FastMCP + Obsidian  │  │    │
│  │  sounddevice├──┐  │  └───┬────┘  │    │  │  Client (httpx)      │  │    │
│  │             │  │  │      │       │    │  └──────────┬───────────┘  │    │
│  └─────────────┘  │  │  ┌───▼────┐  │    │             │              │    │
│                   │  │  │ agent  │  │    └─────────────┼──────────────┘    │
│  ┌─────────────┐  └──┤  │ .py    │  │          stdio   │                   │
│  │  Whisper    │     │  │        ├──┼──────────────────┘                   │
│  │  (base,     ├─────┤  │  FC    │  │                                     │
│  │   CPU int8) │     │  │  loop  │  │    ┌────────────────────────────┐    │
│  └─────────────┘     │  └───┬────┘  │    │  Obsidian Desktop          │    │
│                      │      │       │    │  + Local REST API          │    │
│  ┌─────────────┐     │  ┌───▼────┐  │    │  (127.0.0.1:27124)        │    │
│  │  Piper TTS  │     │  │config  │  │    └────────────┬───────────────┘    │
│  │  (onnx RAM) ├─────┤  │ .py    │  │                 │                    │
│  └─────────────┘     │  └────────┘  │    ┌────────────▼───────────────┐    │
│                      │              │    │  VitaOS Vault (filesystem)  │    │
│                      │  ┌────────┐  │    └────────────────────────────┘    │
│  ┌─────────────┐     │  │ mcp_   │  │                                     │
│  │ Gemini API  │◄────┤  │bridge  │  │                                     │
│  │ (remote)    │     │  │ .py    │  │                                     │
│  └─────────────┘     │  └────────┘  │                                     │
│                      │              │                                     │
│                      └──────────────┘                                     │
└───────────────────────────────────────────────────────────────────────────┘
```

### Component breakdown

The agent is structured as five modules inside `troko-agent/src/troko_agent/`:

#### 1. `config.py` — Configuration

Centralizes all runtime settings. Loaded once at startup.

```python
from pydantic_settings import BaseSettings, SettingsConfigDict
from pathlib import Path

class Settings(BaseSettings):
    # Gemini
    gemini_api_key: str
    gemini_model: str = "gemini-3.5-flash"
    gemini_thinking_budget: int = 0
    gemini_timeout: int = 20000
    gemini_attempts: int = 1

    # Audio
    sample_rate: int = 16000
    block_duration: float = 0.1
    silence_threshold: float = 0.018
    silence_seconds: float = 1.1
    max_record_seconds: int = 15

    # Whisper
    whisper_model: str = "base"
    whisper_device: str = "cpu"
    whisper_compute_type: str = "int8"

    # Piper TTS
    piper_model: Path = Path("models/piper/es_ES-davefx-medium.onnx")
    piper_length_scale: float = 0.88

    # MCP VitaOS bridge
    mcp_server_venv: Path = Path("../mcp-vitaos/.venv/bin/python")
    mcp_server_module: str = "mcp_vitaos.server"
    mcp_server_cwd: Path = Path("../mcp-vitaos")
    mcp_server_src: Path = Path("../mcp-vitaos/src")

    # System prompt
    system_prompt: str = (
        "Eres Troko, asistente personal de voz de Julio en Fedora Linux. "
        "Responde de forma natural, directa y muy breve en español "
        "(1 a 3 oraciones). NUNCA uses asteriscos, listas ni formato Markdown. "
        "Cuando el sistema ejecute save_study_record y te devuelva un borrador, "
        "lee en voz alta un resumen del borrador y pregunta al usuario si lo "
        "confirma o lo descarta. No confirmes ni descartes por tu cuenta."
    )

    # Exit keywords
    exit_keywords: list[str] = [
        "adiós", "adios", "detente", "apágate", "salir"
    ]

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
    )
```

**Key design decisions:**
-   All paths are relative to `troko-agent/` (the working directory at launch).
-   The system prompt encodes the confirmation rule for `save_study_record`
    so that Gemini itself drives the confirmation dialogue.
-   `pydantic-settings` reads from `.env` and environment variables,
    keeping secrets out of code.

#### 2. `audio.py` — Audio pipeline (PipeWire half-duplex)

Encapsulates microphone capture and speech synthesis. Stateful: holds the
loaded Whisper model and Piper voice in memory for the process lifetime.

```python
class AudioPipeline:
    """Half-duplex audio: record → transcribe → synthesize → play."""

    def __init__(self, settings: Settings):
        self._settings = settings
        self._whisper = WhisperModel(
            settings.whisper_model,
            device=settings.whisper_device,
            compute_type=settings.whisper_compute_type,
        )
        self._voice = PiperVoice.load(str(settings.piper_model))
        self._voice.config.length_scale = settings.piper_length_scale

    def record_turn(self) -> np.ndarray:
        """Block until the user speaks and falls silent for silence_seconds.

        Returns raw float32 audio at 16kHz or empty array if nothing captured.
        Uses sounddevice.InputStream with PipeWire backend.
        """
        ...

    def transcribe(self, audio: np.ndarray) -> str:
        """Transcribe audio to text via faster-whisper (CPU int8)."""
        segments, _ = self._whisper.transcribe(
            audio, language="es", vad_filter=True
        )
        return " ".join(s.text.strip() for s in segments).strip()

    def speak(self, text: str) -> None:
        """Synthesize text to WAV in RAM and play via pw-play (blocking).

        Splits text into sentences and plays each one sequentially,
        ensuring the microphone is not capturing during playback
        (half-duplex echo avoidance).
        """
        ...

    def speak_sentences(self, text: str) -> None:
        """Split text on sentence boundaries and call speak() per sentence."""
        clean = text.replace("*", "").replace("#", "").strip()
        if not clean:
            return
        sentences = re.split(r'(?<=[.!?])\s+', clean)
        for sentence in sentences:
            self._speak_one(sentence)

    def _speak_one(self, sentence: str) -> None:
        """Synthesize one sentence to WAV in memory and pipe to pw-play."""
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wav_file:
            self._voice.synthesize_wav(sentence, wav_file)
        subprocess.run(["pw-play", "-"], input=buf.getvalue(), check=True)
```

**Key design decisions:**
-   `record_turn()` is fully blocking. While `pw-play` is running, no
    `InputStream` is open — this is the half-duplex echo-avoidance strategy
    validated in the prototype.
-   The Whisper model and Piper voice are loaded once in `__init__` and kept
    in RAM for the process lifetime (~300 MB total).
-   Sentence-by-sentence playback reduces perceived latency: the user hears
    the first sentence while later ones are still being synthesized.

#### 3. `mcp_bridge.py` — MCP client + dynamic tool mapping

Manages the lifecycle of the MCP server subprocess and provides two
key capabilities:

1.  **Connect to MCP VitaOS** via `stdio_client` and keep the session alive.
2.  **Dynamically map** the server's tool schemas to `google.genai.types.FunctionDeclaration`
    objects so Gemini can call them.

```python
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from google.genai import types

# Mapping from MCP/JSON Schema types to Gemini FunctionDeclaration types
_JSON_TYPE_TO_GEMINI = {
    "string": "STRING",
    "number": "NUMBER",
    "integer": "INTEGER",
    "boolean": "BOOLEAN",
    "array": "ARRAY",
    "object": "OBJECT",
}

class MCPBridge:
    """Manages the MCP VitaOS server subprocess and tool execution."""

    def __init__(self, settings: Settings):
        self._settings = settings
        self._session: ClientSession | None = None
        self._tools: list[types.Tool] = []
        self._tool_names: set[str] = set()

    async def connect(self) -> list[types.Tool]:
        """Launch the MCP server subprocess and initialize the session.

        Returns a list of google.genai.types.Tool objects ready for
        GenerateContentConfig.tools.
        """
        mcp_dir = str(self._settings.mcp_server_cwd.resolve())
        env = os.environ.copy()
        env["PYTHONPATH"] = str(self._settings.mcp_server_src.resolve())

        server_params = StdioServerParameters(
            command=str(self._settings.mcp_server_venv.resolve()),
            args=["-m", self._settings.mcp_server_module],
            cwd=mcp_dir,
            env=env,
        )

        # stdio_client and ClientSession are used as async context managers.
        # We store the contexts to keep them alive for the agent's lifetime.
        self._stdio_ctx = stdio_client(server_params)
        read, write = await self._stdio_ctx.__aenter__()
        self._session_ctx = ClientSession(read, write)
        self._session = await self._session_ctx.__aenter__()
        await self._session.initialize()

        # Discover and map tools
        result = await self._session.list_tools()
        self._tools = self._map_tools(result.tools)
        self._tool_names = {t.name for t in result.tools}
        return self._tools

    def _map_tools(self, mcp_tools) -> list[types.Tool]:
        """Convert MCP tool schemas to google.genai FunctionDeclaration list."""
        declarations = []
        for tool in mcp_tools:
            params = self._convert_schema(tool.inputSchema)
            declarations.append(
                types.FunctionDeclaration(
                    name=tool.name,
                    description=tool.description or "",
                    parameters=params,
                )
            )
        return [types.Tool(function_declarations=declarations)]

    def _convert_schema(self, schema: dict) -> types.Schema | None:
        """Recursively convert a JSON Schema dict to types.Schema."""
        if not schema or schema.get("type") not in _JSON_TYPE_TO_GEMINI:
            return None

        properties = {}
        if "properties" in schema:
            for name, prop in schema["properties"].items():
                prop_type = _JSON_TYPE_TO_GEMINI.get(prop.get("type"), "STRING")
                properties[name] = types.Schema(
                    type=prop_type,
                    description=prop.get("description", ""),
                )

        required = schema.get("required", [])

        return types.Schema(
            type="OBJECT",
            properties=properties,
            required=required,
        )

    async def call_tool(self, name: str, arguments: dict) -> str:
        """Execute an MCP tool and return its text result.

        Returns the tool's text content on success, or an error string
        prefixed with "[ERROR]" on failure (Obsidian down, invalid args, etc.).
        """
        if self._session is None:
            return "[ERROR] MCP session not initialized."
        if name not in self._tool_names:
            return f"[ERROR] Unknown tool: {name}"
        try:
            result = await self._session.call_tool(name, arguments)
            # MCP tool results are a list of content objects
            texts = [c.text for c in result.content if hasattr(c, "text")]
            return "\n".join(texts) if texts else "(sin resultado)"
        except Exception as e:
            return f"[ERROR] Tool '{name}' failed: {e}"

    async def close(self) -> None:
        """Shut down the MCP session and server subprocess."""
        if self._session_ctx:
            await self._session_ctx.__aexit__(None, None, None)
        if self._stdio_ctx:
            await self._stdio_ctx.__aexit__(None, None, None)
```

**Key design decisions:**
-   **Dynamic mapping**: `_map_tools()` converts whatever tools the MCP server
    exposes into Gemini `FunctionDeclaration` objects at startup. If a new
    tool is added to `mcp-vitaos`, the voice agent picks it up automatically
    without code changes.
-   **Error containment**: `call_tool()` never raises. It returns an error
    string that gets fed back to Gemini as the tool result, so Gemini can
    report the error to the user in natural language.
-   **Subprocess lifetime**: The MCP server process (spawned by `stdio_client`)
    lives for the entire agent session. The `connect()`/`close()` pair manages
    async context managers manually to keep the session open across multiple
    conversation turns.

#### 4. `agent.py` — Cerebro LLM + Function Calling loop

Orchestrates the conversation between the user, Gemini, and MCP tools.

```python
from google import genai
from google.genai import types

class TrokoAgent:
    """Conversational agent with Function Calling over MCP tools."""

    def __init__(self, settings: Settings, mcp_bridge: MCPBridge):
        self._settings = settings
        self._bridge = mcp_bridge
        self._client: genai.Client | None = None
        self._chat = None

    async def initialize(self) -> None:
        """Connect to MCP, discover tools, and create the Gemini chat."""
        tools = await self._bridge.connect()

        self._client = genai.Client(
            api_key=self._settings.gemini_api_key,
            http_options=types.HttpOptions(
                timeout=self._settings.gemini_timeout,
                retry_options=types.HttpRetryOptions(
                    attempts=self._settings.gemini_attempts,
                ),
            ),
        )

        self._chat = self._client.chats.create(
            model=self._settings.gemini_model,
            config=types.GenerateContentConfig(
                tools=tools,
                thinking_config=types.ThinkingConfig(
                    thinking_budget=self._settings.gemini_thinking_budget,
                ),
                system_instruction=self._settings.system_prompt,
            ),
        )

    async def process_turn(self, user_text: str) -> str:
        """Send user text to Gemini, handle any Function Calls, return final text.

        The Function Calling loop:
        1. Send user_text to Gemini.
        2. If the response contains function_call parts, execute each via
           MCPBridge.call_tool().
        3. Build a FunctionResponse for each call and send them back to Gemini.
        4. Repeat from step 2 until the response contains only text parts.
        5. Return the concatenated text.

        Raises no exceptions — errors are reported as text to be spoken.
        """
        try:
            response = self._chat.send_message(user_text)
            return await self._resolve_function_calls(response)
        except Exception as e:
            return f"Hubo un error con Gemini: {e}"

    async def _resolve_function_calls(self, response) -> str:
        """Recursively resolve function calls until only text remains."""
        max_iterations = 5  # safety limit to prevent infinite loops

        for _ in range(max_iterations):
            # Collect all function_call parts from the response
            function_calls = []
            text_parts = []

            for candidate in response.candidates:
                for part in candidate.content.parts:
                    if part.function_call:
                        function_calls.append(part.function_call)
                    elif part.text:
                        text_parts.append(part.text)

            if not function_calls:
                # No more function calls — return the text
                return " ".join(text_parts).strip()

            # Execute each function call via MCP
            function_responses = []
            for fc in function_calls:
                result_text = await self._bridge.call_tool(
                    fc.name, dict(fc.args) if fc.args else {}
                )
                function_responses.append(
                    types.Part.from_function_response(
                        name=fc.name,
                        response={"result": result_text},
                    )
                )

            # Send all function results back to Gemini
            response = self._chat.send_message(function_responses)

        return "Se alcanzó el límite de llamadas a herramientas."

    async def shutdown(self) -> None:
        """Clean up MCP bridge."""
        await self._bridge.close()
```

**Key design decisions:**
-   **Non-streaming for tool calls**: `send_message()` (not
    `send_message_stream()`) is used for the tool-calling loop because
    function calls need to be fully resolved before speaking. Streaming is
    not used even for the final response because the sentence-splitting
    logic in `audio.py` already provides incremental playback.
-   **Max iterations = 5**: Prevents runaway tool-call chains. In practice,
    the longest chain is 2 (e.g., `save_study_record` → user confirms →
    `confirm_study_record`), but the confirmation step is a separate
    `process_turn()` call initiated by the user's verbal response.
-   **Error text, not exceptions**: `process_turn()` always returns a string.
    The main loop speaks whatever string it gets. Errors become spoken
    messages, keeping the agent alive.

##### The confirmation flow in detail

The verbal confirmation for `save_study_record` does **not** require special
control flow in `agent.py`. Instead, it works through Gemini's natural
conversation ability, guided by the system prompt:

```text
Turn 1: User → "Registra que estudié Álgebra 45 minutos..."
        Gemini → function_call: save_study_record(...)
        MCP → returns draft content + staging_path
        Gemini → "Preparé un registro: ... ¿Lo confirmo?"
        (Troko speaks this aloud)

Turn 2: User → "Sí, confírmalo"
        Gemini → function_call: confirm_study_record(staging_path=...)
        MCP → confirms, returns final_path
        Gemini → "Registro guardado."
        (Troko speaks this)

   OR

Turn 2: User → "No, descártalo"
        Gemini → function_call: discard_study_record(staging_path=...)
        MCP → deletes staged file
        Gemini → "Registro descartado."
```

This is a natural two-turn conversation. Gemini's context window retains the
staging path from Turn 1, so when the user says "sí" in Turn 2, Gemini knows
which `staging_path` to pass to `confirm_study_record`. The system prompt
instruction ("no confirmes ni descartes por tu cuenta") prevents Gemini from
auto-confirming in Turn 1.

#### 5. `main.py` — Entry point and main loop

Wires everything together and runs the blocking record → think → speak loop.

```python
import asyncio
import sys
import time

async def run() -> None:
    settings = Settings()
    audio = AudioPipeline(settings)
    bridge = MCPBridge(settings)
    agent = TrokoAgent(settings, bridge)

    print("1/4 Cargando audio (Whisper + Piper)... ✓")
    # AudioPipeline already loaded models in __init__

    print("2/4 Conectando con MCP VitaOS...")
    await agent.initialize()
    print("   ✓ Herramientas MCP mapeadas a Gemini")

    print("3/4 Listo.")
    audio.speak("Listo Julio, ¿qué necesitas?")

    try:
        while True:
            # 1. Record
            raw_audio = audio.record_turn()
            if raw_audio.size == 0:
                continue

            # 2. Transcribe
            t0 = time.time()
            user_text = audio.transcribe(raw_audio)
            if not user_text:
                continue
            print(f"Tú ({time.time() - t0:.1f}s STT): {user_text}")

            # 3. Check exit
            if any(kw in user_text.lower() for kw in settings.exit_keywords):
                audio.speak("Hasta luego Julio.")
                break

            # 4. Think (Gemini + MCP tool calls)
            t1 = time.time()
            response_text = await agent.process_turn(user_text)
            print(f"Troko ({time.time() - t1:.1f}s LLM): {response_text}")

            # 5. Speak
            audio.speak_sentences(response_text)

    except KeyboardInterrupt:
        print("\nConversación finalizada.")
    finally:
        await agent.shutdown()

def main():
    asyncio.run(run())

if __name__ == "__main__":
    main()
```

**Key design decisions:**
-   The main loop is intentionally synchronous in structure (sequential steps)
    running inside a single `asyncio.run()`. The only `await` calls are in
    `agent.process_turn()` (Gemini API + MCP tool calls). Audio I/O is
    blocking by design (half-duplex).
-   `KeyboardInterrupt` gracefully shuts down the MCP bridge.
-   Print statements provide a text transcript of the conversation for
    debugging.

### Data flow: complete turn with Function Calling

```text
User speaks
    │
    ▼
sounddevice.InputStream (16kHz, float32)
    │ raw audio
    ▼
faster-whisper.transcribe (base, CPU int8, VAD)
    │ text: "¿Qué tengo pendiente hoy?"
    ▼
TrokoAgent.process_turn(user_text)
    │
    ▼
genai.Chat.send_message(user_text)
    │ response with function_call: get_tasks_today()
    ▼
MCPBridge.call_tool("get_tasks_today", {})
    │
    ▼
mcp.ClientSession.call_tool ──► stdio ──► MCP VitaOS Server
                                              │
                                              ▼
                                   ObsidianClient.search/read
                                              │
                                              ▼
                                   Obsidian REST API (127.0.0.1:27124)
                                              │
                                   ◄──────────┘
    │ tool result JSON
    ▼
genai.Chat.send_message([FunctionResponse])
    │ response with text: "Hoy tienes pendiente..."
    ▼
AudioPipeline.speak_sentences(text)
    │
    ▼
PiperVoice.synthesize_wav (in-memory, per sentence)
    │ WAV bytes
    ▼
subprocess: pw-play - (blocking, sentence by sentence)
    │
    ▼
User hears response. Microphone reopens for next turn.
```

### Project file structure

```text
troko-agent/
├── pyproject.toml                     ← project metadata, dependencies (NEW)
├── .env                               ← GEMINI_API_KEY, PIPER_MODEL, etc.
├── .env.example                       ← template without secrets (NEW)
├── .gitignore                         ← existing
├── ESTADO_FASE2.md                    ← existing — infrastructure validation
├── chat_voz_rapido.py                 ← existing — prototype (kept as reference)
├── test_mcp_bridge.py                 ← existing — MCP bridge validation
├── models/
│   └── piper/
│       ├── es_ES-davefx-medium.onnx   ← existing — Piper voice model
│       └── es_ES-davefx-medium.onnx.json
├── src/
│   └── troko_agent/
│       ├── __init__.py                ← package init
│       ├── config.py                  ← Settings (pydantic-settings)
│       ├── audio.py                   ← AudioPipeline (Whisper + Piper + PipeWire)
│       ├── mcp_bridge.py             ← MCPBridge (stdio_client + tool mapping)
│       ├── agent.py                   ← TrokoAgent (Gemini + FC loop)
│       └── main.py                    ← entry point, main loop
└── tests/
    ├── __init__.py
    ├── conftest.py                    ← shared fixtures, mocks
    ├── test_config.py                 ← Settings loading tests
    ├── test_mcp_bridge_unit.py        ← tool mapping + call_tool tests
    ├── test_agent.py                  ← FC loop + confirmation flow tests
    └── test_audio.py                  ← speak/transcribe tests (mocked I/O)
```

### Dependencies

| Package | Purpose | Version Constraint |
| :--- | :--- | :--- |
| `google-genai` | Gemini SDK with Function Calling | `>=1.0` |
| `mcp` | MCP client (`stdio_client`, `ClientSession`) | `>=2.3` |
| `sounddevice` | Microphone capture via PipeWire | `>=0.5` |
| `faster-whisper` | Local speech-to-text (CPU int8) | `>=1.0` |
| `piper1-gpl` | Local text-to-speech (ONNX in RAM) | `>=1.0` |
| `numpy` | Audio buffer manipulation | `>=1.26` |
| `pydantic` | Data validation | `>=2.0` |
| `pydantic-settings` | `.env` config loading | `>=2.0` |
| `python-dotenv` | `.env` file support | `>=1.0` |
| **Dev** | | |
| `pytest` | Test runner | `>=8.0` |
| `pytest-asyncio` | Async test support | `>=0.23` |
| **System (Fedora RPM)** | | |
| `python3.12` | Python runtime (not Flatpak) | 3.12.x |
| `python3.12-devel` | Headers for C extensions | — |
| `gcc-c++` | Compiler for `piper1-gpl` | — |
| `portaudio-devel` | Required by `sounddevice` | — |
| `pipewire` | Audio server (default on Fedora) | — |

> **Note on Python version:** Fedora's system Python is 3.15, but
> `onnxruntime` (required by `faster-whisper` and `piper1-gpl`) does not yet
> publish wheels for 3.15. The venv is explicitly created with `python3.12`.

### Environment variables (`.env`)

```ini
# Gemini
GEMINI_API_KEY=your-api-key-here

# Piper (paths relative to troko-agent/)
PIPER_MODEL=models/piper/es_ES-davefx-medium.onnx
PIPER_LENGTH_SCALE=0.88

# MCP VitaOS bridge (paths relative to troko-agent/)
MCP_SERVER_VENV=../mcp-vitaos/.venv/bin/python
MCP_SERVER_MODULE=mcp_vitaos.server
MCP_SERVER_CWD=../mcp-vitaos
MCP_SERVER_SRC=../mcp-vitaos/src
```

### Startup sequence

```text
1. Load Settings from .env
2. Instantiate AudioPipeline
   ├── Load Whisper model (base, CPU int8) → ~200 MB RAM
   └── Load Piper voice (ONNX) → ~100 MB RAM
3. Instantiate MCPBridge + TrokoAgent
4. agent.initialize()
   ├── MCPBridge.connect()
   │   ├── Spawn subprocess: ../mcp-vitaos/.venv/bin/python -m mcp_vitaos.server
   │   │   (cwd=../mcp-vitaos, PYTHONPATH=../mcp-vitaos/src)
   │   ├── stdio_client handshake
   │   ├── session.initialize()
   │   ├── session.list_tools() → 8 tools
   │   └── _map_tools() → list[types.Tool] with 8 FunctionDeclarations
   ├── Create genai.Client with HttpOptions(timeout=20000, attempts=1)
   └── Create Chat with tools, thinking_budget=0, system_instruction
5. Speak greeting: "Listo Julio, ¿qué necesitas?"
6. Enter main loop: record → transcribe → process_turn → speak
```

--------------------------------------------------------------------------------

## Alternatives Considered

### Alternative A: SSE transport instead of stdio for MCP

*   **Mechanism**: Run `mcp-vitaos` as a persistent SSE server on
    `127.0.0.1:8808` and connect via `mcp.client.sse`.
*   **Pros**: Decouples the agent from the server process lifecycle. Server
    can be shared with other clients (Antigravity) simultaneously.
*   **Cons**:
    *   Adds network configuration and a port to manage.
    *   The agent would need reconnection logic if the server restarts.
    *   Antigravity already connects to `mcp-vitaos` via its own `stdio`
        config. Two `stdio` clients to the same server are fine — each
        spawns its own subprocess.
    *   `stdio` was already validated in `test_mcp_bridge.py`.
*   **Reason for rejection**: `stdio` is simpler, already proven, and
    self-contained (the agent manages the server's lifecycle).

### Alternative B: Use Ollama (local LLM) instead of Gemini

*   **Mechanism**: Replace `google-genai` with `ollama` Python SDK, use a
    local model like `qwen2.5:7b` with function calling support.
*   **Pros**: Fully offline. No API key, no latency to Google servers, no
    rate limits, no cost.
*   **Cons**:
    *   Local 7B models have significantly worse function-calling accuracy
        compared to `gemini-3.5-flash`. They often hallucinate tool arguments
        or call the wrong tool.
    *   Requires a GPU or accepts 5-10s inference latency on CPU.
    *   The prototype validated Gemini's latency and reliability. Switching
        to Ollama introduces a new untested variable.
*   **Reason for rejection**: Gemini `3.5-flash` with `thinking_budget=0`
    provides reliable function calling at ~1-2s latency. Local LLM is a
    future fallback option (see OQ2), not the primary path.

### Alternative C: Streaming Function Calling

*   **Mechanism**: Use `chat.send_message_stream()` and intercept
    `function_call` chunks mid-stream to start TTS earlier.
*   **Pros**: Could reduce perceived latency by starting to speak the text
    portion of a response before all function calls are resolved.
*   **Cons**:
    *   The `google-genai` SDK's chat-based streaming does not cleanly
        separate function calls from text chunks in the stream. Function
        calls may appear at any point, and the text preceding a function call
        is typically "I'll check that for you" filler that shouldn't be spoken.
    *   The actual user-facing text only appears *after* all function calls
        are resolved (Gemini needs the tool results to formulate its answer).
    *   Adds significant complexity to the response-parsing logic for minimal
        latency benefit.
*   **Reason for rejection**: Non-streaming for the FC loop, then
    sentence-by-sentence playback of the final text, achieves the right
    balance of simplicity and perceived responsiveness.

### Alternative D: Explicit confirmation state machine in agent.py

*   **Mechanism**: Build a state machine in `agent.py` that tracks when
    `save_study_record` was called, waits for the next user turn, pattern-
    matches "sí"/"no", and calls `confirm`/`discard` directly without going
    through Gemini.
*   **Pros**: Deterministic confirmation. No risk of Gemini misinterpreting
    the user's intent or auto-confirming.
*   **Cons**:
    *   Hard-codes the confirmation logic for one specific tool. If other
        tools need confirmation in the future, the state machine must be
        extended each time.
    *   Pattern-matching "sí"/"no" in Spanish is fragile. The user might say
        "dale", "va", "perfecto", "no quiero", "cámbialo" — all valid
        intents that a state machine must enumerate.
    *   Gemini with the system prompt instruction handles this naturally,
        including edge cases like the user asking to modify the draft before
        confirming.
*   **Reason for rejection**: Delegating confirmation to Gemini is more
    flexible, handles natural language variation, and requires zero additional
    code in the agent. The system prompt instruction is sufficient to prevent
    auto-confirmation.

--------------------------------------------------------------------------------

## Non-Functional Requirements

### Security & Privacy

*   The Gemini API key is stored in `.env` (never committed). `.gitignore`
    already excludes `.env`.
*   Audio is captured, transcribed, and synthesized locally. The only data
    sent externally is the transcribed text to the Gemini API (over HTTPS).
*   The MCP server communicates with Obsidian over `localhost:27124` (HTTPS,
    self-signed cert, `verify=False`). No remote network access.
*   The Piper voice model and Whisper model are local files. No external
    downloads at runtime.

### Performance & Latency

| Stage | Target | Measured (prototype) |
| :--- | :--- | :--- |
| STT (record + transcribe) | < 2s | ~1.4s |
| Gemini response (no tools) | < 2s | ~1.2s |
| Gemini + 1 tool call + summary | < 4s | ~3.0s (estimated) |
| TTS per sentence | < 0.5s | ~0.3s |
| **Total (with tool)** | **< 6s** | **~4.7s (estimated)** |

*   Whisper `base` with `int8` on CPU is the latency-optimal choice. `tiny`
    is faster but has poor Spanish accuracy. `small` adds ~1s without
    meaningful quality improvement for short commands.
*   `thinking_budget=0` eliminates Gemini's internal reasoning step, which
    would add 2-5s.
*   `HttpOptions(timeout=20000, attempts=1)` prevents the agent from hanging
    on API outages. One attempt, 20s max, then error.

### Reliability

*   **Obsidian down**: The agent continues running. Tool calls return error
    strings that Gemini verbalizes. The user can still have general
    conversations.
*   **Gemini API down / rate limited**: The `except` block in `process_turn()`
    catches all exceptions and returns an error string. The agent speaks the
    error and waits for the next turn.
*   **MCP server crash**: Currently not auto-recovered (see OQ3). The agent
    will report tool errors for every subsequent call. Restart the agent to
    reconnect.

### Rollout & Rollback

*   The agent is a standalone Python process run from a native Fedora
    terminal: `cd troko-agent && .venv/bin/python -m troko_agent.main`
*   Rolling back means stopping the process (`Ctrl+C` or `kill`).
*   Future: a `systemd --user` service unit for auto-start on login.

--------------------------------------------------------------------------------

## Detailed Implementation Plan

### Target Files to Create

#### 1. `troko-agent/pyproject.toml` (Create)

*   **Type / Scope**: Project configuration (PEP 621)
*   **Proposed Changes**: Define project metadata (`name: troko-agent`,
    `version: 0.1.0`, `python: >=3.12,<3.13`). Declare runtime dependencies:
    `google-genai>=1.0`, `mcp>=2.3`, `sounddevice>=0.5`, `faster-whisper>=1.0`,
    `piper1-gpl>=1.0`, `numpy>=1.26`, `pydantic>=2.0`, `pydantic-settings>=2.0`,
    `python-dotenv>=1.0`. Declare dev dependencies: `pytest>=8.0`,
    `pytest-asyncio>=0.23`. Configure `[tool.pytest.ini_options]` with
    `asyncio_mode = "auto"`. Add `[project.scripts]` entry:
    `troko = "troko_agent.main:main"`.

#### 2. `troko-agent/.env.example` (Create)

*   **Type / Scope**: Configuration template
*   **Proposed Changes**:
    ```ini
    GEMINI_API_KEY=your-api-key-here
    PIPER_MODEL=models/piper/es_ES-davefx-medium.onnx
    PIPER_LENGTH_SCALE=0.88
    ```

#### 3. `troko-agent/src/troko_agent/__init__.py` (Create)

*   **Type / Scope**: Package init
*   **Proposed Changes**: Empty file. Version is in `pyproject.toml`.

#### 4. `troko-agent/src/troko_agent/config.py` (Create)

*   **Type / Scope**: Configuration module
*   **Proposed Changes**: Define `Settings(BaseSettings)` as described in the
    Component breakdown § 1 above. All fields with types, defaults, and
    validation. `model_config = SettingsConfigDict(env_file=".env")`.

#### 5. `troko-agent/src/troko_agent/audio.py` (Create)

*   **Type / Scope**: Audio pipeline module
*   **Proposed Changes**: Define `AudioPipeline` class as described in
    Component breakdown § 2. Methods: `__init__`, `record_turn`,
    `transcribe`, `speak_sentences`, `_speak_one`.
    *   `record_turn()`: Port the `grabar_turno()` logic from
        `chat_voz_rapido.py` — `sounddevice.InputStream`, RMS volume
        detection, silence timeout, max recording time.
    *   `transcribe()`: Wrap `self._whisper.transcribe(audio, language="es",
        vad_filter=True)` and join segment texts.
    *   `speak_sentences()`: Strip markdown artifacts (`*`, `#`), split on
        sentence boundaries (`(?<=[.!?])\s+`), call `_speak_one` per segment.
    *   `_speak_one()`: `PiperVoice.synthesize_wav()` → `io.BytesIO` →
        `subprocess.run(["pw-play", "-"], input=buf.getvalue(), check=True)`.

#### 6. `troko-agent/src/troko_agent/mcp_bridge.py` (Create)

*   **Type / Scope**: MCP client bridge module
*   **Proposed Changes**: Define `MCPBridge` class as described in
    Component breakdown § 3. Methods: `connect`, `_map_tools`,
    `_convert_schema`, `call_tool`, `close`.
    *   The `stdio_client` subprocess is launched with:
        ```python
        command = str(settings.mcp_server_venv.resolve())
        # e.g. "/home/xjx/Proyectos/troko-vitaos/mcp-vitaos/.venv/bin/python"
        args = ["-m", settings.mcp_server_module]
        # ["-m", "mcp_vitaos.server"]
        cwd = str(settings.mcp_server_cwd.resolve())
        # "/home/xjx/Proyectos/troko-vitaos/mcp-vitaos"
        env["PYTHONPATH"] = str(settings.mcp_server_src.resolve())
        # "/home/xjx/Proyectos/troko-vitaos/mcp-vitaos/src"
        ```
    *   `_map_tools()` iterates `mcp_tools`, reads each tool's
        `inputSchema` (a JSON Schema dict), and builds a
        `types.FunctionDeclaration` with matching `parameters: types.Schema`.
    *   `_convert_schema()` maps JSON Schema types to Gemini types:
        `string→STRING`, `number→NUMBER`, `integer→INTEGER`,
        `boolean→BOOLEAN`. Handles `properties`, `required`, and
        `description` fields. Does not handle deeply nested schemas (MCP
        VitaOS tools use flat parameter lists).
    *   `call_tool()` wraps `session.call_tool()` in a try/except. On any
        exception (connection refused if Obsidian is down, timeout, invalid
        args), returns `"[ERROR] ..."` string.

#### 7. `troko-agent/src/troko_agent/agent.py` (Create)

*   **Type / Scope**: Agent orchestration module
*   **Proposed Changes**: Define `TrokoAgent` class as described in
    Component breakdown § 4. Methods: `initialize`, `process_turn`,
    `_resolve_function_calls`, `shutdown`.
    *   `initialize()`: Calls `MCPBridge.connect()` to get tools, creates
        `genai.Client` and `chats.create()` with the tool list and config.
    *   `process_turn(user_text)`: Calls `chat.send_message(user_text)`,
        then delegates to `_resolve_function_calls()`.
    *   `_resolve_function_calls(response)`: Loops up to 5 times. Each
        iteration: extract `function_call` parts → `MCPBridge.call_tool()`
        for each → build `Part.from_function_response()` → `chat.send_message(
        function_responses)`. Exits when no `function_call` parts remain.
    *   `shutdown()`: Calls `MCPBridge.close()`.

#### 8. `troko-agent/src/troko_agent/main.py` (Create)

*   **Type / Scope**: Entry point
*   **Proposed Changes**: Define `async run()` and `main()` as described in
    Component breakdown § 5.
    *   Instantiate `Settings`, `AudioPipeline`, `MCPBridge`, `TrokoAgent`.
    *   Call `agent.initialize()`.
    *   Enter main loop: `record_turn` → `transcribe` → check exit keywords
        → `process_turn` → `speak_sentences`.
    *   `KeyboardInterrupt` handler calls `agent.shutdown()`.
    *   CLI entry point: `def main(): asyncio.run(run())`.

#### 9. `troko-agent/tests/__init__.py` (Create)

*   **Type / Scope**: Test package init
*   **Proposed Changes**: Empty file.

#### 10. `troko-agent/tests/conftest.py` (Create)

*   **Type / Scope**: Shared test fixtures
*   **Proposed Changes**:
    *   `sample_settings` fixture: Returns a `Settings` instance with test
        defaults and a dummy `GEMINI_API_KEY`. All paths pointed at temp dirs.
    *   `mock_mcp_session` fixture: A `MagicMock` for `ClientSession` with
        `list_tools()` returning a predefined set of MCP tool schemas and
        `call_tool()` returning canned results.
    *   `fake_mcp_tools` fixture: Returns a list of mock MCP tool objects
        with `name`, `description`, and `inputSchema` matching the 8 real
        MCP VitaOS tools.

#### 11. `troko-agent/tests/test_config.py` (Create)

*   **Type / Scope**: Unit tests for `config.py`
*   **Proposed Changes**:
    *   Test: `Settings` loads `GEMINI_API_KEY` from environment.
    *   Test: Default values for `sample_rate`, `silence_threshold`,
        `whisper_model`, etc.
    *   Test: `Settings` raises `ValidationError` if `GEMINI_API_KEY` is
        missing.

#### 12. `troko-agent/tests/test_mcp_bridge_unit.py` (Create)

*   **Type / Scope**: Unit tests for `mcp_bridge.py`
*   **Proposed Changes**:
    *   Test: `_map_tools()` converts a list of MCP tool schemas into
        `types.Tool` with correct `FunctionDeclaration` names, descriptions,
        and parameter schemas.
    *   Test: `_convert_schema()` maps `string`, `integer`, `number`,
        `boolean` types correctly.
    *   Test: `_convert_schema()` preserves `required` fields.
    *   Test: `_convert_schema()` handles empty schema (no parameters) → returns `None`.
    *   Test: `call_tool()` returns the tool's text content on success.
    *   Test: `call_tool()` returns `"[ERROR] ..."` when `session.call_tool()`
        raises an exception (simulates Obsidian down).
    *   Test: `call_tool()` returns `"[ERROR] Unknown tool: ..."` for
        unregistered tool names.

    All tests mock `ClientSession` and `stdio_client` — no subprocess, no
    network, no MCP server needed.

#### 13. `troko-agent/tests/test_agent.py` (Create)

*   **Type / Scope**: Unit tests for `agent.py`
*   **Proposed Changes**:
    *   Test: `process_turn()` with a text-only Gemini response (no function
        calls) returns the text directly.
    *   Test: `process_turn()` with a single `function_call` → executes
        `MCPBridge.call_tool()` → feeds result back → returns final text.
    *   Test: `process_turn()` with chained function calls (call A → result →
        call B → result → text) resolves correctly.
    *   Test: `_resolve_function_calls()` stops after `max_iterations` and
        returns a limit-reached message.
    *   Test: **Confirmation flow** — Simulates the two-turn study record
        confirmation:
        1.  Turn 1: User text → Gemini returns `function_call:
            save_study_record(...)` → MCP returns draft → Gemini returns
            text asking for confirmation.
        2.  Turn 2: User text "sí" → Gemini returns `function_call:
            confirm_study_record(staging_path=...)` → MCP confirms → Gemini
            returns "Registro guardado."
    *   Test: **Rejection flow** — Same as above but Turn 2 is "no" → Gemini
        calls `discard_study_record`.
    *   Test: `process_turn()` catches Gemini API exceptions and returns
        an error string.

    All tests mock `genai.Client`, `Chat.send_message`, and `MCPBridge`. No
    real API calls.

#### 14. `troko-agent/tests/test_audio.py` (Create)

*   **Type / Scope**: Unit tests for `audio.py`
*   **Proposed Changes**:
    *   Test: `speak_sentences()` splits text correctly on sentence boundaries.
    *   Test: `speak_sentences()` strips `*` and `#` characters.
    *   Test: `speak_sentences()` skips empty strings.
    *   Test: `_speak_one()` calls `PiperVoice.synthesize_wav` and
        `subprocess.run(["pw-play", "-"])` with the WAV bytes.
    *   Test: `transcribe()` calls `whisper.transcribe()` with correct
        parameters and joins segment texts.

    All tests mock `PiperVoice`, `subprocess.run`, `WhisperModel`, and
    `sounddevice`. No real audio I/O.

### Verification Plan

*   **Build/Install**: `cd troko-agent && .venv/bin/pip install -e ".[dev]"`
    succeeds without errors.
*   **Unit Tests**: `.venv/bin/pytest tests/ -v` — all tests pass.
    *   CI-compatible: no microphone, no PipeWire, no Obsidian, no Gemini API
        key required. All external dependencies are mocked.
*   **Static Analysis**: `ruff check src/ tests/` — zero violations.
*   **Integration Smoke Test (Manual, native Fedora terminal)**:
    1.  Start Obsidian with Local REST API enabled.
    2.  Run `.venv/bin/python -m troko_agent.main`.
    3.  Say "¿Qué tengo pendiente hoy?" → verify real tasks are spoken.
    4.  Say "Captura en Inbox: probar diseño fase 2" → verify file appears
        in `01 Inbox/`.
    5.  Say "Registra que estudié Álgebra 30 minutos, dificultad 5,
        rendimiento 70, hice ejercicios" → verify draft is read aloud →
        say "Sí, confírmalo" → verify file in `04 Estudios/`.
    6.  Close Obsidian → say "¿Qué tengo pendiente?" → verify error is
        spoken without crash.
    7.  Say "Adiós" → verify graceful shutdown.

--------------------------------------------------------------------------------

## Additional Resources

*   [01_mcp_vitaos.md — Phase 1 design](./01_mcp_vitaos.md)
*   [chat_voz_rapido.py — Validated prototype](../../troko-agent/chat_voz_rapido.py)
*   [ESTADO_FASE2.md — Infrastructure validation](../../troko-agent/ESTADO_FASE2.md)
*   [test_mcp_bridge.py — MCP bridge proof of concept](../../troko-agent/test_mcp_bridge.py)
*   [_elephant rules](../../.agents/skills/_elephant/SKILL.md)
*   [google-genai SDK — Function Calling](https://ai.google.dev/gemini-api/docs/function-calling)
*   [MCP Python SDK — stdio_client](https://github.com/modelcontextprotocol/python-sdk)
*   [faster-whisper](https://github.com/SYSTRAN/faster-whisper)
*   [OHF-Voice/piper1-gpl](https://github.com/OHF-Voice/piper1-gpl)
*   [PipeWire — pw-play](https://docs.pipewire.org/page_man_pw-play_1.html)

### Future Improvements

*   **Wake word detection**: Add `openWakeWord` to avoid always-listening.
    The agent would sleep until "Hey Troko" is detected, then activate
    `record_turn()`.
*   **Text-only dev mode**: Accept stdin/stdout instead of microphone/speaker
    for faster development iteration (see OQ1).
*   **Reconnection**: Auto-reconnect to MCP VitaOS if the server subprocess
    dies (see OQ3).
*   **systemd user service**: Package as a `systemd --user` unit for
    auto-start on login.
*   **Ollama fallback**: If Gemini is unavailable, fall back to a local LLM
    with function calling support (see OQ2).
*   **ESP32-S3 relay (Phase 3)**: Expose the agent over WebSocket so the
    ESP32 can stream audio to it and receive TTS audio back.

--------------------------------------------------------------------------------

*Drafted with EGM*
