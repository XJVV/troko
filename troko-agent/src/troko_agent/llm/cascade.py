"""Multi-provider LLM cascade with TPM budgeting, compaction, retries, and cooldowns."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx
from google import genai
from google.genai import errors as genai_errors
from google.genai import types

from troko_agent.llm.canonical_history import (
    CanonicalHistory,
    ToolCallPart,
    to_google_contents,
    to_groq_messages,
)

if TYPE_CHECKING:
    from troko_agent.config import LLMCandidate, Settings
    from troko_agent.mcp.registry import ToolRegistry

logger = logging.getLogger(__name__)

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>\s*", re.DOTALL)
_GROQ_VOICE_GUARDRAIL = (
    "\n\nRegla estricta de salida: responde siempre en español natural en "
    "1 a 3 oraciones cortas, sin listas, viñetas ni asteriscos."
)

_RETRY_IN_RE = re.compile(r"(?:retry|try again) in\s+([0-9hms.]+)", re.IGNORECASE)
_DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")
_DURATION_UNITS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}
_LIMIT_ZERO_RE = re.compile(r"limit:\s*0\b")
_DAILY_MARKERS = ("perday", "per day", "(rpd)", "(tpd)", "daily")
_RECOVERABLE_TOOL_ERROR_CODES = frozenset({"tool_use_failed"})
_RECOVERABLE_TOOL_ERROR_MARKERS = (
    "tool_use_failed",
    "failed to call a function",
    "tool call validation failed",
    "failed_generation",
    "not in request.tools",
)
_MISSING_TOOL_RE = re.compile(r"attempted to call tool '([^']+)' which was not in request\.tools", re.I)


def parse_retry_delay(message: str) -> float | None:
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
class ModelReply:
    """Normalised response from any provider in the cascade."""

    text: str | None = None
    tool_calls: list[ToolCallPart] = field(default_factory=list)
    raw_content: Any = None
    source: str | None = None
    latency_ms: int = 0
    total_tokens: int = 0


class ProviderCallError(Exception):
    """Normalised error raised by a provider adapter."""

    def __init__(
        self,
        status_code: int | None,
        message: str,
        *,
        retry_after: float | None = None,
        error_code: str | None = None,
        is_contract_error: bool = False,
        missing_tool: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.retry_after = retry_after
        self.error_code = error_code
        self.is_contract_error = is_contract_error
        self.missing_tool = missing_tool


def _extract_missing_tool_name(message: str) -> str | None:
    match = _MISSING_TOOL_RE.search(message or "")
    return match.group(1) if match else None


def _is_recoverable_tool_call_error(exc: ProviderCallError) -> bool:
    """True for transient malformed-tool-call 400s that should rotate without cooldown."""
    if exc.is_contract_error:
        return True
    if exc.error_code and exc.error_code.casefold() in _RECOVERABLE_TOOL_ERROR_CODES:
        return True
    lower = exc.message.casefold()
    return any(marker in lower for marker in _RECOVERABLE_TOOL_ERROR_MARKERS)


@dataclass(frozen=True)
class _RateLimit:
    kind: str  # "minute" | "daily" | "unavailable"
    retry_after: float | None


def classify_rate_limit(exc: ProviderCallError) -> _RateLimit:
    """Tell a per-minute 429 from a daily or zero-quota limit."""
    lower = exc.message.lower()
    retry = exc.retry_after if exc.retry_after is not None else parse_retry_delay(exc.message)
    if _LIMIT_ZERO_RE.search(lower):
        return _RateLimit("unavailable", retry)
    if any(marker in lower for marker in _DAILY_MARKERS) or (retry is not None and retry >= 600):
        return _RateLimit("daily", retry)
    return _RateLimit("minute", retry)


def _estimate_tokens_for_json(obj: Any) -> int:
    raw = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
    return max(1, len(raw) // 4)


def _gemini_tools_to_openai(tools: list[types.Tool]) -> list[dict[str, Any]]:
    """Fallback converter when raw ``types.Tool`` objects are injected in tests."""

    def _lower(node: Any) -> Any:
        if isinstance(node, dict):
            out: dict[str, Any] = {}
            for k, v in node.items():
                if k == "type" and isinstance(v, str):
                    out[k] = v.lower()
                else:
                    out[k] = _lower(v)
            if out.pop("nullable", None) is True and isinstance(out.get("type"), str):
                out["type"] = [out["type"], "null"]
            return out
        if isinstance(node, list):
            return [_lower(item) for item in node]
        return node

    payload: list[dict[str, Any]] = []
    for tool in tools:
        for decl in tool.function_declarations or []:
            params: dict[str, Any] = {"type": "object", "properties": {}}
            if decl.parameters is not None:
                params = _lower(decl.parameters.model_dump(exclude_none=True))
            payload.append(
                {
                    "type": "function",
                    "function": {
                        "name": decl.name,
                        "description": decl.description or "",
                        "parameters": params,
                    },
                }
            )
    return payload


class LLMCascade:
    """Resilient multi-provider router with rolling TPM awareness and fallbacks."""

    _TRANSIENT_CODES = frozenset({500, 502, 503, 504})
    _PERMANENT_SKIP_CODES = frozenset({401, 403, 404})
    _BACKOFF_BASE_SECONDS = 1.0
    _RATE_LIMIT_PAUSE_SECONDS = 2.0
    _RPM_WAIT_MAX_SECONDS = 5.0
    _MINUTE_COOLDOWN = (15.0, 120.0, 60.0)
    _DAILY_COOLDOWN = (3600.0, 6 * 3600.0)
    _UNAVAILABLE_COOLDOWN = 6 * 3600.0
    _TRANSIENT_COOLDOWN = 180.0
    _INVALID_ARGUMENT_COOLDOWN = 300.0

    def __init__(
        self,
        settings: Settings,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._clock = clock
        self._cascade: list[LLMCandidate] = settings.resolve_llm_cascade()
        self._client: genai.Client | None = None
        self._http: httpx.AsyncClient | None = None
        self._cooldown_until: dict[str, float] = {}
        self._tpm_usage: dict[str, deque[tuple[float, int]]] = {}
        self._active_candidate_key: str | None = None

    @property
    def candidates(self) -> list[LLMCandidate]:
        return list(self._cascade)

    @property
    def active_model(self) -> str | None:
        return self._active_candidate_key

    @property
    def exhausted_models(self) -> frozenset[str]:
        now = self._clock()
        return frozenset(key for key, until in self._cooldown_until.items() if until > now)

    def clear_cooldowns(self) -> None:
        self._cooldown_until.clear()
        self._tpm_usage.clear()

    def initialize(self) -> None:
        """Initialise Google GenAI and Groq HTTP clients."""
        self._cooldown_until = {}
        self._tpm_usage = {}
        self._active_candidate_key = None

        if any(c.provider == "google" for c in self._cascade):
            self._client = genai.Client(
                api_key=self._settings.gemini_api_key,
                http_options=types.HttpOptions(
                    timeout=self._settings.gemini_timeout,
                    retry_options=types.HttpRetryOptions(attempts=1),
                ),
            )

        if any(c.provider == "groq" for c in self._cascade):
            self._http = httpx.AsyncClient(
                base_url=self._settings.groq_base_url,
                timeout=self._settings.groq_timeout,
            )

    async def shutdown(self) -> None:
        if self._http is not None:
            http, self._http = self._http, None
            await http.aclose()

    # ── TPM & cooldown management ───────────────────────────────────────

    def _in_cooldown(self, key: str) -> bool:
        return self._cooldown_until.get(key, 0.0) > self._clock()

    def _set_cooldown(self, key: str, seconds: float) -> None:
        self._cooldown_until[key] = math.inf if math.isinf(seconds) else self._clock() + seconds

    def _recent_tokens(self, key: str) -> int:
        now = self._clock()
        window = self._tpm_usage.setdefault(key, deque())
        while window and now - window[0][0] >= 60.0:
            window.popleft()
        return sum(tokens for _, tokens in window)

    def _record_tokens(self, key: str, tokens: int) -> None:
        if tokens <= 0:
            return
        self._tpm_usage.setdefault(key, deque()).append((self._clock(), tokens))

    def _would_exceed_groq_tpm(self, candidate: LLMCandidate, estimated_tokens: int) -> bool:
        if candidate.provider != "groq" or self._settings.groq_tpm_limit <= 0:
            return False
        used = self._recent_tokens(candidate.key)
        return (used + estimated_tokens) > self._settings.groq_tpm_limit

    def _register_failure(self, candidate: LLMCandidate, exc: ProviderCallError) -> None:
        code = exc.status_code
        if code == 429:
            limit = classify_rate_limit(exc)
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
        elif code == 413:
            self._set_cooldown(candidate.key, self._MINUTE_COOLDOWN[2])
            logger.warning("⚠ Payload excede TPM en %s (413); rotando", candidate.key)
        elif code in self._PERMANENT_SKIP_CODES:
            self._set_cooldown(candidate.key, math.inf)
            logger.warning(
                "⚠ %s no disponible (%s: clave inválida o modelo inexistente); se descarta",
                candidate.key,
                code,
            )
        elif code == 400:
            if _is_recoverable_tool_call_error(exc):
                logger.warning(
                    "⚠ %s falló al invocar herramienta (400 recuperable); rotando sin espera: %s",
                    candidate.key,
                    exc.message,
                )
            else:
                self._set_cooldown(candidate.key, self._INVALID_ARGUMENT_COOLDOWN)
                logger.warning(
                    "⚠ %s rechazó la configuración/petición (400); pasa a espera %.0f s: %s",
                    candidate.key,
                    self._INVALID_ARGUMENT_COOLDOWN,
                    exc.message,
                )
        elif code in self._TRANSIENT_CODES or code is None:
            self._set_cooldown(candidate.key, self._TRANSIENT_COOLDOWN)
            logger.warning("⚠ %s falla (%s); pasa a espera breve", candidate.key, code)
        else:
            logger.warning("⚠ %s rechazó la petición (%s): %s", candidate.key, code, exc.message)

    # ── routing & execution ─────────────────────────────────────────────

    async def generate(
        self,
        history: CanonicalHistory,
        *,
        tools: ToolRegistry | list[types.Tool] | None = None,
        allow_tools: bool = True,
        extra_system_context: str | None = None,
    ) -> ModelReply:
        """Route a turn across available candidates with retries & TPM protection."""
        windowed = history.windowed(self._settings.max_history_messages)
        summary_prefix = history.summarized_prefix(self._settings.max_history_messages)
        extra_parts = [p for p in (summary_prefix, extra_system_context) if p]
        extra_ctx = "\n\n".join(extra_parts) if extra_parts else None
        last_error: ProviderCallError | None = None

        available = [c for c in self._cascade if not self._in_cooldown(c.key)]
        for idx, candidate in enumerate(available):
            has_fallback = idx < (len(available) - 1)
            if candidate.provider == "groq":
                est_tokens = self._estimate_groq_request_tokens(
                    windowed,
                    candidate.model,
                    tools=tools if allow_tools else None,
                    extra_system_context=extra_ctx,
                )
                if has_fallback and self._would_exceed_groq_tpm(candidate, est_tokens):
                    logger.warning(
                        "⚠ Presupuesto TPM cercano en %s (~%d tokens); rotando preventivamente",
                        candidate.key,
                        est_tokens,
                    )
                    self._set_cooldown(candidate.key, 20.0)
                    continue

            try:
                reply = await self._call_with_retries(
                    candidate,
                    windowed,
                    tools=tools if allow_tools else None,
                    extra_system_context=extra_ctx,
                )
            except ProviderCallError as exc:
                last_error = exc
                self._register_failure(candidate, exc)
                continue

            if self._active_candidate_key != candidate.key:
                if self._active_candidate_key is not None:
                    logger.warning(
                        "⚠ %s no disponible; usando %s",
                        self._active_candidate_key,
                        candidate.key,
                    )
                self._active_candidate_key = candidate.key
            reply.source = candidate.key
            if reply.total_tokens > 0:
                self._record_tokens(candidate.key, reply.total_tokens)
            return reply

        if last_error is not None:
            raise last_error
        raise ProviderCallError(429, "Todos los candidatos de la cascada están en espera.")

    async def _call_with_retries(
        self,
        candidate: LLMCandidate,
        windowed: list[Any],
        *,
        tools: ToolRegistry | list[types.Tool] | None,
        extra_system_context: str | None = None,
    ) -> ModelReply:
        max_attempts = max(1, self._settings.gemini_attempts)
        attempt = 0
        waited_for_rate_limit = False

        while True:
            attempt += 1
            try:
                if candidate.provider == "google":
                    return await self._call_google(
                        candidate.model,
                        windowed,
                        tools=tools,
                        extra_system_context=extra_system_context,
                    )
                return await self._call_groq(
                    candidate.model,
                    windowed,
                    tools=tools,
                    extra_system_context=extra_system_context,
                )
            except ProviderCallError as exc:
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
                    limit = classify_rate_limit(exc)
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

    # ── provider adapters ───────────────────────────────────────────────

    def _system_prompt_for(
        self, candidate_key: str, *, extra_system_context: str | None = None
    ) -> str:
        base = (
            f"{self._settings.system_prompt}\n\n"
            f"Modelo LLM activo en este turno: {candidate_key}."
        )
        if extra_system_context:
            return f"{base}\n\n{extra_system_context}"
        return base

    def _resolve_google_tools(
        self, tools: ToolRegistry | list[types.Tool] | None
    ) -> list[types.Tool] | None:
        if tools is None:
            return None
        if isinstance(tools, list):
            return tools or None
        google_tools = tools.to_google_tools()
        return google_tools or None

    def _resolve_openai_tools(
        self, tools: ToolRegistry | list[types.Tool] | None
    ) -> list[dict[str, Any]]:
        if tools is None:
            return []
        if isinstance(tools, list):
            return _gemini_tools_to_openai(tools)
        return tools.to_openai_tools(compact=True)

    def _estimate_groq_request_tokens(
        self,
        windowed: list[Any],
        model: str,
        *,
        tools: ToolRegistry | list[types.Tool] | None,
        extra_system_context: str | None = None,
    ) -> int:
        system = (
            self._system_prompt_for(f"groq:{model}", extra_system_context=extra_system_context)
            + _GROQ_VOICE_GUARDRAIL
        )
        msgs = to_groq_messages(windowed, system)
        oai_tools = self._resolve_openai_tools(tools)
        return _estimate_tokens_for_json(msgs) + (
            _estimate_tokens_for_json(oai_tools) if oai_tools else 0
        )

    async def _call_google(
        self,
        model: str,
        windowed: list[Any],
        *,
        tools: ToolRegistry | list[types.Tool] | None,
        extra_system_context: str | None = None,
    ) -> ModelReply:
        if self._client is None:
            raise ProviderCallError(401, "Cliente de Google AI Studio no inicializado.")

        google_tools = self._resolve_google_tools(tools)
        contents = to_google_contents(windowed, model)
        t0 = self._clock()
        outer_timeout = max(2.0, (self._settings.gemini_timeout / 1000.0) + 5.0)

        async def _invoke(*, include_thinking: bool) -> Any:
            config_kwargs: dict[str, Any] = {
                "system_instruction": self._system_prompt_for(
                    f"google:{model}", extra_system_context=extra_system_context
                ),
                "tools": google_tools,
            }
            if include_thinking and model.startswith("gemini-"):
                config_kwargs["thinking_config"] = types.ThinkingConfig(
                    thinking_budget=self._settings.gemini_thinking_budget,
                )
            config = types.GenerateContentConfig(**config_kwargs)
            return await asyncio.wait_for(
                asyncio.to_thread(
                    self._client.models.generate_content,  # type: ignore[union-attr]
                    model=model,
                    contents=contents,
                    config=config,
                ),
                timeout=outer_timeout,
            )

        try:
            response = await _invoke(include_thinking=True)
        except genai_errors.APIError as exc:
            # Some Gemini variants reject thinking_config with 400; retry once without it.
            if exc.code == 400 and "thinking" in str(exc).lower():
                try:
                    response = await _invoke(include_thinking=False)
                except genai_errors.APIError as retry_exc:
                    raise ProviderCallError(
                        retry_exc.code,
                        str(retry_exc),
                        error_code=getattr(retry_exc, "status", None),
                    ) from retry_exc
            else:
                raise ProviderCallError(
                    exc.code,
                    str(exc),
                    error_code=getattr(exc, "status", None),
                ) from exc
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise ProviderCallError(504, f"Timeout en {model}") from exc
        except (httpx.HTTPError, OSError) as exc:
            raise ProviderCallError(503, f"Error de red con {model}: {exc}") from exc

        latency_ms = max(0, int((self._clock() - t0) * 1000))
        candidates = getattr(response, "candidates", None) or []
        if not candidates:
            return ModelReply(text=None, latency_ms=latency_ms)

        content = getattr(candidates[0], "content", None)
        parts = getattr(content, "parts", None) or []

        tool_calls: list[ToolCallPart] = []
        texts: list[str] = []
        for part in parts:
            fc = getattr(part, "function_call", None)
            if fc is not None:
                fc_id = getattr(fc, "id", None)
                call_id = (
                    fc_id if isinstance(fc_id, str) and fc_id else f"call_{uuid.uuid4().hex[:8]}"
                )
                tool_calls.append(
                    ToolCallPart(
                        id=call_id,
                        name=fc.name,
                        arguments=dict(fc.args) if fc.args else {},
                    )
                )
                continue
            text = getattr(part, "text", None)
            if isinstance(text, str) and getattr(part, "thought", None) is not True:
                texts.append(text)

        usage_meta = getattr(response, "usage_metadata", None)
        total_tokens = int(getattr(usage_meta, "total_token_count", 0) or 0)

        if tool_calls:
            return ModelReply(
                tool_calls=tool_calls,
                raw_content=content,
                latency_ms=latency_ms,
                total_tokens=total_tokens,
            )
        finish_reason = str(getattr(candidates[0], "finish_reason", "") or "")
        if "MALFORMED_FUNCTION_CALL" in finish_reason.upper():
            raise ProviderCallError(
                400,
                f"Llamada a herramienta malformada en {model} ({finish_reason})",
                error_code="tool_use_failed",
                is_contract_error=True,
            )
        return ModelReply(
            text="".join(texts) or None,
            latency_ms=latency_ms,
            total_tokens=total_tokens,
        )

    async def _call_groq(
        self,
        model: str,
        windowed: list[Any],
        *,
        tools: ToolRegistry | list[types.Tool] | None,
        extra_system_context: str | None = None,
    ) -> ModelReply:
        if self._http is None or not self._settings.groq_api_key:
            raise ProviderCallError(401, "GROQ_API_KEY no configurada.")

        system = (
            self._system_prompt_for(f"groq:{model}", extra_system_context=extra_system_context)
            + _GROQ_VOICE_GUARDRAIL
        )
        messages = to_groq_messages(windowed, system)
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": 0.4,
        }
        tools_payload = self._resolve_openai_tools(tools)
        if tools_payload:
            payload["tools"] = tools_payload
            payload["tool_choice"] = "auto"

        lowered = model.lower()
        if "qwen" in lowered:
            payload["reasoning_effort"] = "none"
        elif "gpt-oss" in lowered:
            payload["reasoning_effort"] = "low"

        headers = {
            "Authorization": f"Bearer {self._settings.groq_api_key}",
            "Content-Type": "application/json",
        }
        t0 = self._clock()
        try:
            resp = await self._http.post("/chat/completions", json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise ProviderCallError(504, f"Timeout en Groq ({model})") from exc
        except httpx.HTTPError as exc:
            raise ProviderCallError(503, f"Error de red en Groq ({model}): {exc}") from exc

        latency_ms = max(0, int((self._clock() - t0) * 1000))
        if resp.status_code >= 400:
            retry_after: float | None = None
            raw_ra = resp.headers.get("retry-after")
            if raw_ra:
                try:
                    retry_after = float(raw_ra)
                except ValueError:
                    retry_after = None
            err_code: str | None = None
            try:
                err_obj = resp.json().get("error", {})
                if isinstance(err_obj, dict):
                    raw_code = err_obj.get("code")
                    err_code = str(raw_code) if raw_code else None
                    err_msg = str(err_obj.get("message") or resp.text)
                else:
                    err_msg = resp.text
            except Exception:  # noqa: BLE001
                err_msg = resp.text
            missing_tool = _extract_missing_tool_name(err_msg)
            is_contract = resp.status_code == 400 and (
                bool(missing_tool)
                or (err_code is not None and err_code.casefold() in _RECOVERABLE_TOOL_ERROR_CODES)
                or any(m in err_msg.casefold() for m in _RECOVERABLE_TOOL_ERROR_MARKERS)
            )
            raise ProviderCallError(
                resp.status_code,
                err_msg,
                retry_after=retry_after,
                error_code=err_code,
                is_contract_error=is_contract,
                missing_tool=missing_tool,
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise ProviderCallError(502, f"Respuesta no válida de Groq ({model})") from exc

        usage = data.get("usage") or {}
        total_tokens = int(usage.get("total_tokens") or 0) or _estimate_tokens_for_json(payload)

        choices = data.get("choices") or []
        if not choices:
            return ModelReply(text=None, latency_ms=latency_ms, total_tokens=total_tokens)

        message = choices[0].get("message") or {}
        raw_tool_calls = message.get("tool_calls") or []
        if raw_tool_calls:
            parsed_calls: list[ToolCallPart] = []
            for tc in raw_tool_calls:
                fn = tc.get("function") or {}
                fn_name = str(fn.get("name", ""))
                raw_args = fn.get("arguments")
                if raw_args is None or raw_args == "":
                    args_dict: dict[str, Any] = {}
                elif isinstance(raw_args, dict):
                    args_dict = dict(raw_args)
                elif isinstance(raw_args, str):
                    try:
                        decoded = json.loads(raw_args)
                    except json.JSONDecodeError as exc:
                        raise ProviderCallError(
                            400,
                            f"Argumentos JSON inválidos para la herramienta '{fn_name}': {exc}",
                            error_code="tool_use_failed",
                            is_contract_error=True,
                            missing_tool=fn_name or None,
                        ) from exc
                    if not isinstance(decoded, dict):
                        raise ProviderCallError(
                            400,
                            f"Los argumentos de '{fn_name}' deben ser un objeto JSON.",
                            error_code="tool_use_failed",
                            is_contract_error=True,
                            missing_tool=fn_name or None,
                        )
                    args_dict = decoded
                else:
                    raise ProviderCallError(
                        400,
                        f"Tipo de argumentos no válido para '{fn_name}'.",
                        error_code="tool_use_failed",
                        is_contract_error=True,
                        missing_tool=fn_name or None,
                    )
                parsed_calls.append(
                    ToolCallPart(
                        id=tc.get("id") or f"call_{uuid.uuid4().hex[:8]}",
                        name=fn_name,
                        arguments=args_dict,
                    )
                )
            return ModelReply(
                tool_calls=parsed_calls,
                latency_ms=latency_ms,
                total_tokens=total_tokens,
            )

        text = _THINK_BLOCK_RE.sub("", message.get("content") or "").strip()
        return ModelReply(text=text or None, latency_ms=latency_ms, total_tokens=total_tokens)
