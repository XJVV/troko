"""Troko conversational agent — Gemini + Function Calling over MCP."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from google import genai
from google.genai import errors as genai_errors
from google.genai import types

if TYPE_CHECKING:
    from troko_agent.config import Settings
    from troko_agent.mcp_bridge import MCPBridge

logger = logging.getLogger(__name__)


class TrokoAgent:
    """Orchestrates Gemini, MCP tool calls, and conversation state."""

    _MAX_FC_ITERATIONS = 5
    _TRANSIENT_CODES = frozenset({503, 504})
    _BACKOFF_BASE_SECONDS = 1.0  # waits 1 s, then 2 s, ...
    _UNAVAILABLE_MESSAGE = (
        "Gemini no está disponible en este momento. Inténtalo de nuevo en unos segundos."
    )

    def __init__(self, settings: Settings, mcp_bridge: MCPBridge) -> None:
        self._settings = settings
        self._bridge = mcp_bridge
        self._client: genai.Client | None = None
        self._chat: Any = None

    # ── lifecycle ───────────────────────────────────────────────────────

    async def initialize(self) -> None:
        """Connect to MCP, discover tools, and create the Gemini chat."""
        tools = await self._bridge.connect()

        self._client = genai.Client(
            api_key=self._settings.gemini_api_key,
            http_options=types.HttpOptions(
                timeout=self._settings.gemini_timeout,
                # Retries live in ``_send`` (spoken error, backoff, 503/504 only).
                # Keep the SDK at one attempt so the two layers don't multiply.
                retry_options=types.HttpRetryOptions(attempts=1),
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

    async def shutdown(self) -> None:
        """Clean up MCP bridge."""
        await self._bridge.close()

    # ── conversation turn ───────────────────────────────────────────────

    async def process_turn(self, user_text: str) -> str:
        """Send *user_text* to Gemini, resolve any tool calls, return text.

        Never raises — errors are returned as speakable strings.
        """
        if self._chat is None:
            return "Hubo un error con Gemini: sesión no inicializada."
        try:
            response = await self._send(user_text)
            return await self._resolve_function_calls(response)
        except Exception as exc:  # noqa: BLE001
            if self._is_transient(exc):
                return self._UNAVAILABLE_MESSAGE
            return f"Hubo un error con Gemini: {exc}"

    # ── Gemini transport with retries ───────────────────────────────────

    @classmethod
    def _is_transient(cls, exc: Exception) -> bool:
        return isinstance(exc, genai_errors.APIError) and exc.code in cls._TRANSIENT_CODES

    async def _send(self, message: Any) -> Any:
        """Call ``chat.send_message`` retrying transient 503/504 with backoff.

        Chat history is only recorded after a successful response, so a retry
        never duplicates the user turn. Tool calls are not re-run: only the
        Gemini request is repeated.
        """
        max_attempts = max(1, self._settings.gemini_attempts)
        attempt = 0
        while True:
            attempt += 1
            try:
                return await asyncio.to_thread(self._chat.send_message, message)
            except Exception as exc:
                if not self._is_transient(exc) or attempt >= max_attempts:
                    raise
                delay = self._BACKOFF_BASE_SECONDS * 2 ** (attempt - 1)
                logger.warning(
                    "Gemini %s (intento %d/%d); reintentando en %.0f s",
                    exc.code, attempt, max_attempts, delay,
                )
                await asyncio.sleep(delay)

    # ── Function Calling loop ───────────────────────────────────────────

    async def _resolve_function_calls(self, response: Any) -> str:
        """Resolve function calls until only text remains."""
        for _ in range(self._MAX_FC_ITERATIONS):
            function_calls: list[Any] = []
            text_parts: list[str] = []

            for candidate in getattr(response, "candidates", None) or []:
                content = getattr(candidate, "content", None)
                parts = getattr(content, "parts", None) or []
                for part in parts:
                    if getattr(part, "function_call", None):
                        function_calls.append(part.function_call)
                    elif getattr(part, "text", None):
                        text_parts.append(part.text)

            if not function_calls:
                return " ".join(text_parts).strip() or "(sin respuesta)"

            # Execute every tool call and collect responses
            fc_response_parts: list[types.Part] = []
            for fc in function_calls:
                result_text = await self._bridge.call_tool(
                    fc.name,
                    dict(fc.args) if fc.args else {},
                )
                fc_response_parts.append(
                    types.Part.from_function_response(
                        name=fc.name,
                        response={"result": result_text},
                    )
                )

            # Feed results back to Gemini without blocking MCP's event loop
            response = await self._send(fc_response_parts)

        return "Se alcanzó el límite de llamadas a herramientas."
