"""Multi-provider LLM orchestration with MCP Function Calling loop."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx
from google import genai
from google.genai import errors as genai_errors
from google.genai import types

if TYPE_CHECKING:
    from troko_agent.config import LLMCandidate, Settings
    from troko_agent.mcp_bridge import MCPBridge

logger = logging.getLogger(__name__)

# What a spoken "yes" can look like. Deliberately strict: every word must be one of these
# and at least one must be a real affirmation, so "si mañana puedo" or "no, déjalo" never
# count. (The model never decides whether the user confirmed; this rule does.)
_YES_CORE = frozenset(
    "si dale claro confirmo confirmado hazlo adelante procede ok okay vale aplicalo "
    "correcto exacto afirmativo acuerdo".split()
)
_YES_FILLER = frozenset(
    "por favor porfa que gracias ya muy bien esta de eso es asi lo quiero troko".split()
)
_MAX_PENDING = 10


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def reads_as_yes(text: str) -> bool:
    """True if *text* is a short, unambiguous spoken or typed "yes"."""
    tokens = re.findall(r"[a-z]+", _fold(text))
    if not tokens or len(tokens) > 6:
        return False
    if not all(token in _YES_CORE or token in _YES_FILLER for token in tokens):
        return False
    return any(token in _YES_CORE for token in tokens)


_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>\s*", re.DOTALL)
_GROQ_VOICE_GUARDRAIL = (
    "\n\nRegla estricta de salida: responde siempre en español natural en "
    "1 a 3 oraciones cortas, sin listas, viñetas ni asteriscos."
)

# "Please retry in 46.1s" (Google), "try again in 1m26.4s" / "245ms" (Groq), "10h17m5s"
_RETRY_IN_RE = re.compile(r"(?:retry|try again) in\s+([0-9hms.]+)", re.IGNORECASE)
_DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")
_DURATION_UNITS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}
_LIMIT_ZERO_RE = re.compile(r"limit:\s*0\b")
# NOTE: the bare word "quota" is deliberately NOT a marker: every Google free-tier 429
# starts with "You exceeded your current quota", whether the limit is per minute or per day.
_DAILY_MARKERS = ("perday", "per day", "(rpd)", "(tpd)", "daily")


def _parse_retry_delay(message: str) -> float | None:
    """Seconds suggested by an error message ("retry in 46s"), or None."""
    match = _RETRY_IN_RE.search(message)
    if not match:
        return None
    total = sum(
        float(value) * _DURATION_UNITS[unit]
        for value, unit in _DURATION_PART_RE.findall(match.group(1))
    )
    return total or None


@dataclass
class _ToolCall:
    id: str
    name: str
    args: dict[str, Any]


@dataclass(frozen=True)
class _PendingCall:
    """A destructive tool call held until the user says yes."""

    id: str
    name: str
    args: dict[str, Any]


@dataclass
class _ModelReply:
    text: str | None = None
    tool_calls: list[_ToolCall] = field(default_factory=list)
    # Google only: the model's Content exactly as returned. Gemini 3 requires the
    # thought signatures inside it to be sent back with function calls (else HTTP 400).
    raw_content: Any = None
    # ``provider:model`` that produced this reply (filled in by the cascade).
    source: str | None = None


class _ProviderCallError(Exception):
    """Normalised error raised by a provider adapter."""

    def __init__(self, status_code: int | None, message: str, *, retry_after: float | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.retry_after = retry_after


@dataclass(frozen=True)
class _RateLimit:
    kind: str  # "minute" | "daily" | "unavailable"
    retry_after: float | None


def _classify_rate_limit(exc: _ProviderCallError) -> _RateLimit:
    """Tell a per-minute 429 (recovers in seconds) from a daily one (recovers in hours)."""
    lower = exc.message.lower()
    retry = exc.retry_after if exc.retry_after is not None else _parse_retry_delay(exc.message)
    if _LIMIT_ZERO_RE.search(lower):  # "limit: 0" -> this model has no free quota at all
        return _RateLimit("unavailable", retry)
    if any(marker in lower for marker in _DAILY_MARKERS) or (retry is not None and retry >= 600):
        return _RateLimit("daily", retry)
    return _RateLimit("minute", retry)


class TrokoAgent:
    """Orchestrates the LLM cascade, MCP tool calls, and conversation state."""

    _MAX_FC_ITERATIONS = 5
    _TRANSIENT_CODES = frozenset({500, 502, 503, 504})
    _PERMANENT_SKIP_CODES = frozenset({401, 403, 404})
    _BACKOFF_BASE_SECONDS = 1.0  # waits 1 s, then 2 s, ...
    _RATE_LIMIT_PAUSE_SECONDS = 2.0  # wait when a per-minute 429 doesn't say how long
    _RPM_WAIT_MAX_SECONDS = 5.0  # never make the user wait longer than this on one model
    # How long a candidate is skipped after failing. Time-based (not "forever") so a
    # long-running Troko picks the preferred models up again once their quota resets.
    _MINUTE_COOLDOWN = (15.0, 120.0, 60.0)  # (min, max, default) seconds
    _DAILY_COOLDOWN = (3600.0, 6 * 3600.0)  # (min, max) seconds
    _UNAVAILABLE_COOLDOWN = 6 * 3600.0
    _TRANSIENT_COOLDOWN = 180.0
    _UNAVAILABLE_MESSAGE = (
        "Los modelos no están disponibles en este momento. Inténtalo de nuevo en unos segundos."
    )
    _QUOTA_EXHAUSTED_MESSAGE = (
        "Todos los modelos alcanzaron su límite por ahora. Inténtalo de nuevo en un momento."
    )
    _GENERIC_ERROR_MESSAGE = "Hubo un error con el modelo. Inténtalo de nuevo."

    def __init__(
        self,
        settings: Settings,
        mcp_bridge: MCPBridge,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._bridge = mcp_bridge
        self._clock = clock
        self._cascade: list[LLMCandidate] = settings.resolve_llm_cascade()
        self._client: genai.Client | None = None
        self._http: httpx.AsyncClient | None = None
        self._tools: list[types.Tool] = []
        self._initialized = False
        self._history: list[dict[str, Any]] = []
        self._pending: list[_PendingCall] = []
        self._cooldown_until: dict[str, float] = {}
        self._active_candidate_key: str | None = None

    @property
    def active_model(self) -> str | None:
        """Identifier (``provider:model``) of the last candidate that responded."""
        return self._active_candidate_key

    @property
    def pending_actions(self) -> list[dict[str, Any]]:
        """Actions held for the user's next answer (name and arguments)."""
        return [{"name": call.name, "args": call.args} for call in self._pending]

    @property
    def exhausted_models(self) -> frozenset[str]:
        """``provider:model`` keys currently in cooldown (skipped by the cascade)."""
        now = self._clock()
        return frozenset(key for key, until in self._cooldown_until.items() if until > now)

    # ── lifecycle ───────────────────────────────────────────────────────

    async def initialize(self) -> None:
        """Connect MCP bridge and initialise provider clients."""
        self._tools = await self._bridge.connect()
        self._history = []
        self._pending = []
        self._cooldown_until = {}
        self._active_candidate_key = None

        if any(c.provider == "google" for c in self._cascade):
            self._client = genai.Client(
                api_key=self._settings.gemini_api_key,
                http_options=types.HttpOptions(
                    timeout=self._settings.gemini_timeout,
                    # Retries and cascade fallbacks live in TrokoAgent.
                    retry_options=types.HttpRetryOptions(attempts=1),
                ),
            )

        if any(c.provider == "groq" for c in self._cascade):
            self._http = httpx.AsyncClient(
                base_url=self._settings.groq_base_url,
                timeout=self._settings.groq_timeout,
            )

        self._initialized = True

    async def shutdown(self) -> None:
        """Close HTTP clients and MCP bridge cleanly."""
        self._initialized = False
        if self._http is not None:
            http, self._http = self._http, None
            await http.aclose()
        await self._bridge.close()

    # ── conversation turn ───────────────────────────────────────────────

    async def process_turn(self, user_text: str) -> str:
        """Record *user_text*, resolve any MCP tool calls across the cascade, return text."""
        if not self._initialized:
            return "Hubo un error con el agente: sesión no inicializada."

        # A held action only counts for the very next user message, and only a clear
        # "yes" runs it, with exactly the arguments that were held.
        confirmed: list[_PendingCall] = []
        if self._pending:
            held, self._pending = self._pending, []
            if reads_as_yes(user_text):
                confirmed = held
            else:
                logger.warning("⏹ Acción pendiente descartada (no hubo confirmación)")

        self._history.append({"role": "user", "content": user_text})
        try:
            if confirmed:
                await self._run_confirmed(confirmed)
            for _ in range(self._MAX_FC_ITERATIONS):
                reply = await self._send_with_cascade()

                if reply.tool_calls:
                    self._history.append(
                        {
                            "role": "assistant",
                            "content": reply.text,
                            "tool_calls": [
                                {"id": tc.id, "name": tc.name, "args": tc.args}
                                for tc in reply.tool_calls
                            ],
                            "google_content": reply.raw_content,
                            "source": reply.source,
                        }
                    )
                    for tc in reply.tool_calls:
                        if self._bridge.requires_confirmation(tc.name):
                            self._hold(tc)
                            tool_result = self._confirmation_notice(tc)
                        else:
                            tool_result = self._clip_tool_result(
                                await self._bridge.call_tool(tc.name, tc.args)
                            )
                        self._history.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "name": tc.name,
                                "content": tool_result,
                            }
                        )
                    continue

                final_text = (reply.text or "").strip()
                if not final_text:
                    return "(sin respuesta)"
                if self._pending and "?" not in final_text:
                    final_text += " ¿Lo confirmas?"  # never leave a held action unasked
                self._history.append({"role": "assistant", "content": final_text})
                return final_text

            return "Se alcanzó el límite de llamadas a herramientas."
        except _ProviderCallError as exc:
            self._close_failed_turn()
            logger.error("Turno fallido (%s): %s", exc.status_code, exc.message)
            if exc.status_code == 429:
                return self._QUOTA_EXHAUSTED_MESSAGE
            return self._UNAVAILABLE_MESSAGE
        except Exception:
            self._close_failed_turn()
            logger.exception("Error inesperado en el turno")
            return self._GENERIC_ERROR_MESSAGE  # details go to the log, never to the voice

    @staticmethod
    def _describe(call: _ToolCall | _PendingCall) -> str:
        return f"{call.name}({json.dumps(call.args, ensure_ascii=False)[:300]})"

    def _hold(self, call: _ToolCall) -> None:
        """Keep a destructive call for the user's answer instead of running it."""
        already = any(p.name == call.name and p.args == call.args for p in self._pending)
        if not already and len(self._pending) < _MAX_PENDING:
            self._pending.append(_PendingCall(call.id, call.name, call.args))
        logger.warning("⏸ Pendiente de confirmación: %s", self._describe(call))

    def _confirmation_notice(self, call: _ToolCall) -> str:
        return (
            f"[CONFIRMACIÓN REQUERIDA] {self._describe(call)} NO se ha ejecutado todavía. "
            "Pregunta al usuario en una sola frase si confirma, diciendo qué se va a hacer. "
            "El sistema la ejecutará solo si responde que sí en su próximo mensaje; "
            "no vuelvas a llamar a la herramienta."
        )

    async def _run_confirmed(self, calls: list[_PendingCall]) -> None:
        """Run the actions the user just confirmed, exactly as they were held."""
        self._history.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": c.id, "name": c.name, "args": c.args} for c in calls],
                "google_content": None,
                "source": None,
            }
        )
        for call in calls:
            logger.warning("▶ Ejecutando acción confirmada: %s", self._describe(call))
            result = self._clip_tool_result(await self._bridge.call_tool(call.name, call.args))
            self._history.append(
                {"role": "tool", "tool_call_id": call.id, "name": call.name, "content": result}
            )

    def _clip_tool_result(self, text: str) -> str:
        """Cap a tool result before it enters the history (Groq's free tier is ~8k tokens/min)."""
        limit = self._settings.max_tool_result_chars
        if limit <= 0 or len(text) <= limit:
            return text
        omitted = len(text) - limit
        return (
            f"{text[:limit]}\n[... recortado: {omitted} caracteres omitidos. "
            "Pide algo más específico si necesitas el resto.]"
        )

    def _close_failed_turn(self) -> None:
        """Keep the history well-formed after a turn that failed part-way."""
        if not self._history:
            return
        last_role = self._history[-1]["role"]
        if last_role == "user":
            self._history.pop()  # nothing happened: forget the unanswered question
        elif last_role == "tool":
            # Tools already ran (e.g. a draft was saved): keep their results so the
            # model remembers them, and close the exchange so roles stay valid.
            self._history.append(
                {"role": "assistant", "content": "(No pude completar la respuesta.)"}
            )

    # ── cascade routing ─────────────────────────────────────────────────

    def _in_cooldown(self, key: str) -> bool:
        return self._cooldown_until.get(key, 0.0) > self._clock()

    def _set_cooldown(self, key: str, seconds: float) -> None:
        self._cooldown_until[key] = math.inf if math.isinf(seconds) else self._clock() + seconds

    async def _send_with_cascade(self) -> _ModelReply:
        """Try candidates in priority order; any failure moves on to the next one."""
        last_error: _ProviderCallError | None = None

        for candidate in self._cascade:
            if self._in_cooldown(candidate.key):
                continue

            try:
                reply = await self._call_with_retries(candidate)
            except _ProviderCallError as exc:
                last_error = exc
                self._register_failure(candidate, exc)
                continue

            if self._active_candidate_key != candidate.key:
                if self._active_candidate_key is not None:
                    logger.warning(
                        "⚠ %s no disponible; usando %s", self._active_candidate_key, candidate.key
                    )
                self._active_candidate_key = candidate.key
            reply.source = candidate.key
            return reply

        if last_error is not None:
            raise last_error
        raise _ProviderCallError(429, "Todos los candidatos de la cascada están en espera.")

    def _register_failure(self, candidate: LLMCandidate, exc: _ProviderCallError) -> None:
        """Decide how long *candidate* sits out after *exc* (and say so on the console)."""
        code = exc.status_code
        if code == 429:
            limit = _classify_rate_limit(exc)
            if limit.kind == "unavailable":
                cooldown, why = self._UNAVAILABLE_COOLDOWN, "sin cuota gratuita (limit: 0)"
            elif limit.kind == "daily":
                low, high = self._DAILY_COOLDOWN
                cooldown = min(max(limit.retry_after or 0.0, low), high)
                why = "cuota diaria agotada"
            else:
                low, high, default = self._MINUTE_COOLDOWN
                cooldown = min(max(limit.retry_after or default, low), high)
                why = "límite por minuto"
            self._set_cooldown(candidate.key, cooldown)
            logger.warning("⚠ %s en %s; pasa a espera %.0f s", why, candidate.key, cooldown)
        elif code in self._PERMANENT_SKIP_CODES:
            self._set_cooldown(candidate.key, math.inf)
            logger.warning(
                "⚠ %s no disponible (%s: clave inválida o modelo inexistente); se descarta",
                candidate.key,
                code,
            )
        elif code in self._TRANSIENT_CODES or code is None:
            self._set_cooldown(candidate.key, self._TRANSIENT_COOLDOWN)
            logger.warning("⚠ %s falla (%s); pasa a espera breve", candidate.key, code)
        else:
            # e.g. 400: rejected *this* request (malformed tool call, bad schema...).
            # Skip it for this call only; a later request may be fine.
            logger.warning("⚠ %s rechazó la petición (%s): %s", candidate.key, code, exc.message)

    async def _call_with_retries(self, candidate: LLMCandidate) -> _ModelReply:
        """One provider call: transient 5xx backoff + a short wait for per-minute 429s."""
        max_attempts = max(1, self._settings.gemini_attempts)
        attempt = 0
        waited_for_rate_limit = False

        while True:
            attempt += 1
            try:
                if candidate.provider == "google":
                    return await self._call_google(candidate.model)
                return await self._call_groq(candidate.model)
            except _ProviderCallError as exc:
                if exc.status_code in self._TRANSIENT_CODES and attempt < max_attempts:
                    delay = self._BACKOFF_BASE_SECONDS * 2 ** (attempt - 1)
                    logger.warning(
                        "%s devolvió %s (intento %d/%d); reintentando en %.0f s",
                        candidate.key,
                        exc.status_code,
                        attempt,
                        max_attempts,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue

                if exc.status_code == 429 and not waited_for_rate_limit:
                    limit = _classify_rate_limit(exc)
                    if limit.kind == "minute":
                        wait = (
                            self._RATE_LIMIT_PAUSE_SECONDS
                            if limit.retry_after is None
                            else limit.retry_after
                        )
                        if wait <= self._RPM_WAIT_MAX_SECONDS:
                            waited_for_rate_limit = True
                            await asyncio.sleep(wait)
                            continue

                raise

    # ── sliding window history ──────────────────────────────────────────

    def _windowed_history(self) -> list[dict[str, Any]]:
        """Recent messages, always starting at a user message.

        Starting at a user message guarantees a tool result is never sent without
        the assistant tool call that produced it. The current turn is always kept
        whole, even if it alone exceeds the limit.
        """
        history = self._history
        limit = max(2, self._settings.max_history_messages)
        if len(history) <= limit:
            return list(history)
        current_turn = max(i for i, m in enumerate(history) if m["role"] == "user")
        start = min(len(history) - limit, current_turn)
        while start < current_turn and history[start]["role"] != "user":
            start += 1
        return list(history[start:])

    def _system_prompt_for(self, candidate_key: str) -> str:
        return (
            f"{self._settings.system_prompt}\n\n"
            f"Modelo LLM activo en este turno: {candidate_key}."
        )

    # ── Google AI Studio adapter ────────────────────────────────────────

    def _segments(self) -> list[list[dict[str, Any]]]:
        """The windowed history split into turns (each one starts at a user message)."""
        segments: list[list[dict[str, Any]]] = []
        for msg in self._windowed_history():
            if msg["role"] == "user" or not segments:
                segments.append([])
            segments[-1].append(msg)
        return segments

    def _build_google_contents(self, model: str) -> list[Any]:
        """History as Gemini ``Content``.

        A thought signature only works with the model that produced it. So a turn's
        tool exchange is replayed natively only if *this* model made all of its calls;
        otherwise it is handed over as plain text (no function parts, nothing to validate).
        """
        target = f"google:{model}"
        contents: list[Any] = []
        for segment in self._segments():
            calls = [m for m in segment if m["role"] == "assistant" and m.get("tool_calls")]
            replayable = all(
                m.get("google_content") is not None and m.get("source") == target for m in calls
            )
            contents.extend(
                self._native_contents(segment) if replayable else self._collapsed_contents(segment)
            )
        return contents

    @staticmethod
    def _native_contents(messages: list[dict[str, Any]]) -> list[Any]:
        contents: list[Any] = []
        pending_tool_parts: list[types.Part] = []

        def _flush_tools() -> None:
            nonlocal pending_tool_parts
            if pending_tool_parts:
                contents.append(types.Content(role="user", parts=pending_tool_parts))
                pending_tool_parts = []

        for msg in messages:
            role = msg["role"]
            if role == "tool":
                pending_tool_parts.append(
                    types.Part.from_function_response(
                        name=msg["name"],
                        response={"result": msg["content"]},
                    )
                )
                continue

            _flush_tools()
            if role == "user":
                contents.append(
                    types.Content(role="user", parts=[types.Part.from_text(text=msg["content"])])
                )
            elif role == "assistant":
                if msg.get("google_content") is not None:
                    # Replay exactly what Gemini returned (keeps thought signatures).
                    contents.append(msg["google_content"])
                    continue
                parts: list[types.Part] = []
                if msg.get("content"):
                    parts.append(types.Part.from_text(text=msg["content"]))
                for tc in msg.get("tool_calls") or []:
                    parts.append(
                        types.Part.from_function_call(
                            name=tc["name"], args=dict(tc.get("args") or {})
                        )
                    )
                if parts:
                    contents.append(types.Content(role="model", parts=parts))

        _flush_tools()
        return contents

    @staticmethod
    def _collapsed_contents(messages: list[dict[str, Any]]) -> list[Any]:
        """One turn with its tool exchange written as text inside the user message."""
        results = {m["tool_call_id"]: m["content"] for m in messages if m["role"] == "tool"}
        lines = [
            f"- {tc['name']}({json.dumps(tc.get('args') or {}, ensure_ascii=False)}) "
            f"→ {results.get(tc['id'], '(sin resultado)')}"
            for m in messages
            if m["role"] == "assistant"
            for tc in m.get("tool_calls") or []
        ]
        parts = [types.Part.from_text(text=messages[0]["content"])]
        if lines:
            parts.append(
                types.Part.from_text(
                    text="[Herramientas ya ejecutadas para esta petición; usa sus resultados "
                    "y no las repitas]\n" + "\n".join(lines)
                )
            )
        contents: list[Any] = [types.Content(role="user", parts=parts)]
        for msg in messages[1:]:
            if msg["role"] == "assistant" and not msg.get("tool_calls") and msg.get("content"):
                contents.append(
                    types.Content(role="model", parts=[types.Part.from_text(text=msg["content"])])
                )
        return contents

    async def _call_google(self, model: str) -> _ModelReply:
        if self._client is None:
            raise _ProviderCallError(401, "Cliente de Google AI Studio no inicializado.")

        config_kwargs: dict[str, Any] = {
            "system_instruction": self._system_prompt_for(f"google:{model}"),
            "tools": self._tools or None,
        }
        # Gemma 4 models reject Gemini's thinking_config parameter.
        if model.startswith("gemini-"):
            config_kwargs["thinking_config"] = types.ThinkingConfig(
                thinking_budget=self._settings.gemini_thinking_budget,
            )

        config = types.GenerateContentConfig(**config_kwargs)
        contents = self._build_google_contents(model)

        try:
            response = await asyncio.to_thread(
                self._client.models.generate_content,
                model=model,
                contents=contents,
                config=config,
            )
        except genai_errors.APIError as exc:
            raise _ProviderCallError(exc.code, str(exc)) from exc
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise _ProviderCallError(504, f"Timeout en {model}") from exc
        except (httpx.HTTPError, OSError) as exc:
            raise _ProviderCallError(503, f"Error de red con {model}: {exc}") from exc

        candidates = getattr(response, "candidates", None) or []
        if not candidates:
            return _ModelReply(text=None)

        content = getattr(candidates[0], "content", None)
        parts = getattr(content, "parts", None) or []

        tool_calls: list[_ToolCall] = []
        texts: list[str] = []
        for part in parts:
            fc = getattr(part, "function_call", None)
            if fc is not None:
                fc_id = getattr(fc, "id", None)
                call_id = (
                    fc_id if isinstance(fc_id, str) and fc_id else f"call_{uuid.uuid4().hex[:8]}"
                )
                tool_calls.append(
                    _ToolCall(
                        id=call_id,
                        name=fc.name,
                        args=dict(fc.args) if fc.args else {},
                    )
                )
                continue
            text = getattr(part, "text", None)
            if isinstance(text, str) and getattr(part, "thought", None) is not True:
                texts.append(text)

        if tool_calls:
            return _ModelReply(tool_calls=tool_calls, raw_content=content)
        return _ModelReply(text="".join(texts) or None)

    # ── Groq (OpenAI-compatible) adapter ────────────────────────────────

    def _build_openai_tools(self) -> list[dict[str, Any]]:
        tools_payload: list[dict[str, Any]] = []
        for tool in self._tools:
            for decl in tool.function_declarations or []:
                params: dict[str, Any] = {"type": "object", "properties": {}}
                if decl.parameters is not None:
                    dumped = decl.parameters.model_dump(exclude_none=True)
                    # Convert Gemini uppercase type names to JSON Schema lowercase
                    params = self._lowercase_schema_types(dumped)
                tools_payload.append(
                    {
                        "type": "function",
                        "function": {
                            "name": decl.name,
                            "description": decl.description or "",
                            "parameters": params,
                        },
                    }
                )
        return tools_payload

    @classmethod
    def _lowercase_schema_types(cls, node: Any) -> Any:
        if isinstance(node, dict):
            out: dict[str, Any] = {}
            for k, v in node.items():
                if k == "type" and isinstance(v, str):
                    out[k] = v.lower()
                else:
                    out[k] = cls._lowercase_schema_types(v)
            # Gemini marks optional values with ``nullable``; JSON Schema uses a type union.
            if out.pop("nullable", None) is True and isinstance(out.get("type"), str):
                out["type"] = [out["type"], "null"]
            return out
        if isinstance(node, list):
            return [cls._lowercase_schema_types(item) for item in node]
        return node

    def _build_openai_messages(self, model: str | None = None) -> list[dict[str, Any]]:
        system_prompt = (
            self._system_prompt_for(f"groq:{model}")
            if model
            else self._settings.system_prompt
        )
        messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": system_prompt + _GROQ_VOICE_GUARDRAIL,
            }
        ]
        for msg in self._windowed_history():
            role = msg["role"]
            if role == "user":
                messages.append({"role": "user", "content": msg["content"]})
            elif role == "assistant":
                entry: dict[str, Any] = {
                    "role": "assistant",
                    "content": msg.get("content") or "",
                }
                if msg.get("tool_calls"):
                    entry["tool_calls"] = [
                        {
                            "id": tc["id"],
                            "type": "function",
                            "function": {
                                "name": tc["name"],
                                "arguments": json.dumps(tc.get("args") or {}, ensure_ascii=False),
                            },
                        }
                        for tc in msg["tool_calls"]
                    ]
                messages.append(entry)
            elif role == "tool":
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": msg["tool_call_id"],
                        "content": msg["content"],
                    }
                )
        return messages

    async def _call_groq(self, model: str) -> _ModelReply:
        if self._http is None or not self._settings.groq_api_key:
            raise _ProviderCallError(401, "GROQ_API_KEY no configurada.")

        payload: dict[str, Any] = {
            "model": model,
            "messages": self._build_openai_messages(model),
            "temperature": 0.4,
        }
        tools_payload = self._build_openai_tools()
        if tools_payload:
            payload["tools"] = tools_payload
            payload["tool_choice"] = "auto"

        # Keep voice latency low and save TPM: no extended reasoning.
        lowered = model.lower()
        if "qwen" in lowered:
            payload["reasoning_effort"] = "none"
        elif "gpt-oss" in lowered:
            payload["reasoning_effort"] = "low"

        headers = {
            "Authorization": f"Bearer {self._settings.groq_api_key}",
            "Content-Type": "application/json",
        }

        try:
            resp = await self._http.post("/chat/completions", json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise _ProviderCallError(504, f"Timeout en Groq ({model})") from exc
        except httpx.HTTPError as exc:
            raise _ProviderCallError(503, f"Error de red en Groq ({model}): {exc}") from exc

        if resp.status_code >= 400:
            retry_after: float | None = None
            raw_ra = resp.headers.get("retry-after")
            if raw_ra:
                try:
                    retry_after = float(raw_ra)
                except ValueError:
                    retry_after = None
            try:
                err_msg = resp.json().get("error", {}).get("message", resp.text)
            except Exception:  # noqa: BLE001
                err_msg = resp.text
            raise _ProviderCallError(resp.status_code, err_msg, retry_after=retry_after)

        try:
            data = resp.json()
        except ValueError as exc:
            raise _ProviderCallError(502, f"Respuesta no válida de Groq ({model})") from exc
        choices = data.get("choices") or []
        if not choices:
            return _ModelReply(text=None)

        message = choices[0].get("message") or {}
        raw_tool_calls = message.get("tool_calls") or []
        if raw_tool_calls:
            parsed_calls: list[_ToolCall] = []
            for tc in raw_tool_calls:
                fn = tc.get("function") or {}
                raw_args = fn.get("arguments") or "{}"
                try:
                    args_dict = (
                        json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                    )
                except json.JSONDecodeError:
                    args_dict = {}
                parsed_calls.append(
                    _ToolCall(
                        id=tc.get("id") or f"call_{uuid.uuid4().hex[:8]}",
                        name=fn.get("name", ""),
                        args=args_dict,
                    )
                )
            return _ModelReply(tool_calls=parsed_calls)

        text = _THINK_BLOCK_RE.sub("", message.get("content") or "").strip()
        return _ModelReply(text=text or None)
