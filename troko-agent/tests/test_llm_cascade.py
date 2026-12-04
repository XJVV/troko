"""Tests for Troko's multi-provider LLM cascade, 429 rotation, and history window."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from google.genai import errors as genai_errors
from google.genai import types

from tests.conftest import make_gemini_response
from troko_agent.agent import TrokoAgent
from troko_agent.config import DEFAULT_LLM_CASCADE, ConfigError, Settings


@pytest.fixture()
def cascade_settings(sample_settings: Settings) -> Settings:
    sample_settings.groq_api_key = "gsk_test_key"
    sample_settings.llm_cascade = list(DEFAULT_LLM_CASCADE)
    return sample_settings


@pytest.fixture()
def mock_bridge() -> MagicMock:
    bridge = MagicMock()
    bridge.connect = AsyncMock(
        return_value=[
            types.Tool(
                function_declarations=[
                    types.FunctionDeclaration(
                        name="get_tasks_today",
                        description="Lista tareas de hoy",
                    )
                ]
            )
        ]
    )
    bridge.call_tool = AsyncMock(return_value="Estudiar Álgebra")
    bridge.close = AsyncMock()
    bridge.requires_confirmation = MagicMock(return_value=False)
    return bridge


def _api_error(code: int, message: str = "rate limit") -> genai_errors.APIError:
    return genai_errors.APIError(
        code, {"error": {"code": code, "message": message, "status": "RESOURCE_EXHAUSTED"}}
    )


class TestCascadeConfig:
    def test_default_cascade_starts_with_flash_pool_and_ends_with_gemma4(
        self, cascade_settings: Settings
    ) -> None:
        resolved = [c.key for c in cascade_settings.resolve_llm_cascade()]
        assert resolved == [
            "google:gemini-3.8-flash",
            "google:gemini-3.6-flash",
            "google:gemini-3-flash",
            "google:gemini-4-hydrogen",
            "groq:openai/gpt-oss-120b",
            "groq:qwen/qwen3.8-27b",
            "google:gemini-3.5-flash-lite",
            "google:gemini-3.1-flash-lite",
            "google:gemma-4-31b-it",
        ]

    def test_skips_groq_when_groq_api_key_is_absent(self, sample_settings: Settings) -> None:
        assert sample_settings.groq_api_key is None
        resolved = [c.key for c in sample_settings.resolve_llm_cascade()]
        assert all(not key.startswith("groq:") for key in resolved)
        assert resolved[0] == "google:gemini-3.8-flash"
        assert resolved[-1] == "google:gemma-4-31b-it"

    def test_explicit_gemini_model_override_is_promoted_first(
        self, sample_settings: Settings
    ) -> None:
        sample_settings.gemini_model = "gemini-3.6-flash"
        resolved = [c.key for c in sample_settings.resolve_llm_cascade()]
        assert resolved[0] == "google:gemini-3.6-flash"
        assert resolved.count("google:gemini-3.6-flash") == 1

    def test_unknown_provider_raises_config_error(self, sample_settings: Settings) -> None:
        sample_settings.llm_cascade = ["mistral:mistral-large"]
        with pytest.raises(ConfigError, match="Proveedor LLM no soportado"):
            sample_settings.resolve_llm_cascade()


class TestCascadeRuntime:
    @pytest.mark.asyncio
    async def test_rotates_horizontally_on_daily_429_and_remembers_exhaustion(
        self, cascade_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        with patch("troko_agent.agent.genai.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client_cls.return_value = mock_client

            called_models: list[str] = []

            def fake_generate(*, model: str, contents, config):
                called_models.append(model)
                if model == "gemini-3.8-flash":
                    raise _api_error(429, "Quota exceeded for GenerateRequestsPerDay")
                return make_gemini_response(text="Listo en 3.6.")

            mock_client.models.generate_content.side_effect = fake_generate

            agent = TrokoAgent(cascade_settings, mock_bridge)
            await agent.initialize()
            try:
                r1 = await agent.process_turn("Hola")
                r2 = await agent.process_turn("¿Sigues ahí?")
            finally:
                await agent.shutdown()

        assert r1 == "Listo en 3.6."
        assert r2 == "Listo en 3.6."
        # Second turn goes straight to gemini-3.6-flash without wasting a call on 3.8
        assert called_models == ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.6-flash"]
        assert "google:gemini-3.8-flash" in agent.exhausted_models

    @pytest.mark.asyncio
    async def test_falls_back_to_groq_with_tool_calling_and_strips_qwen_think(
        self, cascade_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        cascade_settings.llm_cascade = [
            "google:gemini-3.8-flash",
            "groq:openai/gpt-oss-120b",
            "groq:qwen/qwen3.8-27b",
        ]

        groq_payloads: list[dict] = []

        def groq_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            groq_payloads.append(body)
            if body["model"] == "openai/gpt-oss-120b":
                # First call asks for MCP tool, second hits daily TPD limit
                has_tool_result = any(m["role"] == "tool" for m in body["messages"])
                if not has_tool_result:
                    return httpx.Response(
                        200,
                        json={
                            "choices": [
                                {
                                    "message": {
                                        "role": "assistant",
                                        "content": None,
                                        "tool_calls": [
                                            {
                                                "id": "call_1",
                                                "type": "function",
                                                "function": {
                                                    "name": "get_tasks_today",
                                                    "arguments": "{}",
                                                },
                                            }
                                        ],
                                    }
                                }
                            ]
                        },
                    )
                return httpx.Response(
                    429,
                    json={"error": {"message": "Rate limit reached for tokens per day (TPD)"}},
                )

            # Qwen receives the full tool result history and answers without <think>
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "<think>razonamiento interno</think>Tienes Álgebra hoy.",
                            }
                        }
                    ]
                },
            )

        with patch("troko_agent.agent.genai.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client.models.generate_content.side_effect = _api_error(
                429, "Quota exceeded PerDay"
            )
            mock_client_cls.return_value = mock_client

            agent = TrokoAgent(cascade_settings, mock_bridge)
            await agent.initialize()
            assert agent._http is not None
            await agent._http.aclose()
            agent._http = httpx.AsyncClient(
                base_url=cascade_settings.groq_base_url,
                transport=httpx.MockTransport(groq_handler),
            )
            try:
                reply = await agent.process_turn("¿Qué tengo pendiente?")
            finally:
                await agent.shutdown()

        assert reply == "Tienes Álgebra hoy."
        mock_bridge.call_tool.assert_awaited_once_with("get_tasks_today", {})
        assert groq_payloads[-1]["model"] == "qwen/qwen3.8-27b"
        assert groq_payloads[-1]["reasoning_effort"] == "none"

    @pytest.mark.asyncio
    async def test_gemma4_omits_thinking_config(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        sample_settings.llm_cascade = ["google:gemma-4-31b-it"]
        with patch("troko_agent.agent.genai.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client.models.generate_content.return_value = make_gemini_response(
                text="Respuesta desde Gemma 4."
            )
            mock_client_cls.return_value = mock_client

            agent = TrokoAgent(sample_settings, mock_bridge)
            await agent.initialize()
            try:
                reply = await agent.process_turn("Hola")
            finally:
                await agent.shutdown()

        assert reply == "Respuesta desde Gemma 4."
        cfg = mock_client.models.generate_content.call_args.kwargs["config"]
        assert cfg.thinking_config is None

    def test_windowed_history_never_orphans_tool_message(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        sample_settings.max_history_messages = 3
        agent = TrokoAgent(sample_settings, mock_bridge)
        agent._history = [
            {"role": "user", "content": "Turno 1"},
            {"role": "assistant", "content": "Resp 1"},
            {"role": "user", "content": "Turno 2"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "c1", "name": "get_tasks_today", "args": {}}],
            },
            {"role": "tool", "tool_call_id": "c1", "name": "get_tasks_today", "content": "OK"},
            {"role": "assistant", "content": "Listo."},
        ]
        trimmed = agent._windowed_history()
        assert trimmed[0]["role"] == "user"
        assert trimmed[0]["content"] == "Turno 2"


# ── resilience: classification, cooldowns, signatures, error mapping ───

GENERIC_QUOTA = "You exceeded your current quota, please check your plan and billing details."
PER_DAY = "quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier"
TWO_MODELS = ["google:gemini-3.8-flash", "google:gemini-3.6-flash"]


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _server_error(code: int) -> genai_errors.ServerError:
    return genai_errors.ServerError(
        code, {"error": {"code": code, "message": "high demand", "status": "UNAVAILABLE"}}
    )


@asynccontextmanager
async def _agent(
    settings: Settings,
    bridge: MagicMock,
    *,
    generate=None,
    clock: FakeClock | None = None,
    groq_handler=None,
) -> AsyncIterator[tuple[TrokoAgent, MagicMock]]:
    with patch("troko_agent.agent.genai.Client") as client_cls:
        client = MagicMock()
        client_cls.return_value = client
        if generate is not None:
            client.models.generate_content.side_effect = generate
        agent = TrokoAgent(settings, bridge, **({"clock": clock} if clock else {}))
        await agent.initialize()
    if groq_handler is not None:
        await agent._http.aclose()
        agent._http = httpx.AsyncClient(
            base_url=settings.groq_base_url, transport=httpx.MockTransport(groq_handler)
        )
    try:
        yield agent, client
    finally:
        await agent.shutdown()


def _function_parts(contents: list) -> list:
    """Every function_call / function_response part inside *contents*."""
    return [
        part
        for content in contents
        for part in content.parts
        if getattr(part, "function_call", None) is not None
        or getattr(part, "function_response", None) is not None
    ]


def _recorder(models: list[str], failing: dict[str, Exception]):
    """generate_content stub: raises ``failing[model]`` or answers with plain text."""

    def generate(*, model: str, contents, config):
        models.append(model)
        if model in failing:
            raise failing[model]
        return make_gemini_response(text=f"ok {model}")

    return generate


class TestRateLimitHandling:
    @pytest.mark.asyncio
    async def test_generic_google_429_is_a_short_cooldown_not_a_daily_exhaustion(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        """Every free-tier 429 says "exceeded your current quota": that is not a daily limit."""
        sample_settings.llm_cascade = TWO_MODELS
        clock, models = FakeClock(), []
        generate = _recorder(models, {"gemini-3.8-flash": _api_error(429, GENERIC_QUOTA)})

        with patch("troko_agent.agent.asyncio.sleep", new_callable=AsyncMock):
            async with _agent(sample_settings, mock_bridge, generate=generate, clock=clock) as (
                agent, _
            ):
                assert await agent.process_turn("Hola") == "ok gemini-3.6-flash"
                assert "google:gemini-3.8-flash" in agent.exhausted_models

                clock.now += 30  # still cooling down: straight to 3.6
                models.clear()
                await agent.process_turn("Otra")
                assert models == ["gemini-3.6-flash"]

                clock.now += 40  # > 60 s since the failure: 3.8 gets another chance
                models.clear()
                await agent.process_turn("Otra más")
                assert models[0] == "gemini-3.8-flash"
                assert agent.exhausted_models == frozenset({"google:gemini-3.8-flash"})

    @pytest.mark.asyncio
    async def test_daily_limit_keeps_the_model_out_for_hours_then_retries(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        sample_settings.llm_cascade = TWO_MODELS
        clock, models = FakeClock(), []
        generate = _recorder(
            models, {"gemini-3.8-flash": _api_error(429, f"{GENERIC_QUOTA} {PER_DAY}")}
        )

        async with _agent(sample_settings, mock_bridge, generate=generate, clock=clock) as (
            agent, _
        ):
            await agent.process_turn("Hola")
            assert models == ["gemini-3.8-flash", "gemini-3.6-flash"]  # no pointless wait/retry

            clock.now += 30 * 60
            models.clear()
            await agent.process_turn("Otra")
            assert models == ["gemini-3.6-flash"]

            clock.now += 31 * 60  # > 1 h: probe the preferred model again
            models.clear()
            await agent.process_turn("Otra más")
            assert models[0] == "gemini-3.8-flash"

    @pytest.mark.asyncio
    async def test_short_retry_hint_waits_once_and_stays_on_the_same_model(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        sample_settings.llm_cascade = TWO_MODELS
        models: list[str] = []
        calls = {"n": 0}

        def generate(*, model: str, contents, config):
            models.append(model)
            calls["n"] += 1
            if calls["n"] == 1:
                raise _api_error(429, f"{GENERIC_QUOTA} Please retry in 2s")
            return make_gemini_response(text="listo")

        with patch("troko_agent.agent.asyncio.sleep", new_callable=AsyncMock) as sleep:
            async with _agent(sample_settings, mock_bridge, generate=generate) as (agent, _):
                assert await agent.process_turn("Hola") == "listo"

        assert models == ["gemini-3.8-flash", "gemini-3.8-flash"]
        sleep.assert_awaited_once_with(2.0)

    @pytest.mark.asyncio
    async def test_long_retry_hint_rotates_immediately_without_making_the_user_wait(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        sample_settings.llm_cascade = TWO_MODELS
        models: list[str] = []
        generate = _recorder(
            models, {"gemini-3.8-flash": _api_error(429, f"{GENERIC_QUOTA} Please retry in 46s")}
        )

        with patch("troko_agent.agent.asyncio.sleep", new_callable=AsyncMock) as sleep:
            async with _agent(sample_settings, mock_bridge, generate=generate) as (agent, _):
                assert await agent.process_turn("Hola") == "ok gemini-3.6-flash"

        assert models == ["gemini-3.8-flash", "gemini-3.6-flash"]
        sleep.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_limit_zero_means_no_free_quota_and_is_skipped_for_hours(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        sample_settings.llm_cascade = TWO_MODELS
        clock, models = FakeClock(), []
        msg = f"{GENERIC_QUOTA}\n* Quota exceeded for metric: x, limit: 0, model: gemini-3.8-flash"
        generate = _recorder(models, {"gemini-3.8-flash": _api_error(429, msg)})

        async with _agent(sample_settings, mock_bridge, generate=generate, clock=clock) as (
            agent, _
        ):
            await agent.process_turn("Hola")
            clock.now += 3 * 3600
            models.clear()
            await agent.process_turn("Otra")
            assert models == ["gemini-3.6-flash"]


class TestOtherFailures:
    @pytest.mark.asyncio
    async def test_persistent_503_rotates_to_the_next_model(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        sample_settings.llm_cascade = TWO_MODELS
        clock, models = FakeClock(), []
        generate = _recorder(models, {"gemini-3.8-flash": _server_error(503)})

        with patch("troko_agent.agent.asyncio.sleep", new_callable=AsyncMock) as sleep:
            async with _agent(sample_settings, mock_bridge, generate=generate, clock=clock) as (
                agent, _
            ):
                assert await agent.process_turn("Hola") == "ok gemini-3.6-flash"

                assert models == ["gemini-3.8-flash"] * 3 + ["gemini-3.6-flash"]
                assert [c.args[0] for c in sleep.await_args_list] == [1.0, 2.0]

                models.clear()  # next turn does not pay the 3 attempts again...
                await agent.process_turn("Otra")
                assert models == ["gemini-3.6-flash"]

                clock.now += 181  # ...until the 180s transient cooldown has passed
                models.clear()
                await agent.process_turn("Otra más")
                assert models[0] == "gemini-3.8-flash"

    @pytest.mark.asyncio
    async def test_httpx_timeout_from_the_google_sdk_is_handled_as_a_504(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        sample_settings.llm_cascade = TWO_MODELS
        models: list[str] = []
        generate = _recorder(models, {"gemini-3.8-flash": httpx.ReadTimeout("timed out")})

        with patch("troko_agent.agent.asyncio.sleep", new_callable=AsyncMock):
            async with _agent(sample_settings, mock_bridge, generate=generate) as (agent, _):
                assert await agent.process_turn("Hola") == "ok gemini-3.6-flash"

        assert models.count("gemini-3.8-flash") == sample_settings.gemini_attempts

    @pytest.mark.asyncio
    async def test_invalid_key_or_missing_model_is_dropped_for_the_session(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        sample_settings.llm_cascade = TWO_MODELS
        clock, models = FakeClock(), []
        generate = _recorder(models, {"gemini-3.8-flash": _api_error(404, "model not found")})

        async with _agent(sample_settings, mock_bridge, generate=generate, clock=clock) as (
            agent, _
        ):
            await agent.process_turn("Hola")
            clock.now += 24 * 3600
            models.clear()
            await agent.process_turn("Otra")
            assert models == ["gemini-3.6-flash"]

    @pytest.mark.asyncio
    async def test_groq_tool_use_failed_rotates_without_blacklisting_the_model(
        self, cascade_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        cascade_settings.llm_cascade = ["groq:openai/gpt-oss-120b", "groq:qwen/qwen3.8-27b"]
        models: list[str] = []

        def groq_handler(request: httpx.Request) -> httpx.Response:
            model = json.loads(request.content)["model"]
            models.append(model)
            if model == "openai/gpt-oss-120b":
                return httpx.Response(
                    400,
                    json={"error": {"message": "Failed to call a function", "code": "tool_use_failed"}},
                )
            return httpx.Response(200, json={"choices": [{"message": {"content": "Hecho."}}]})

        async with _agent(cascade_settings, mock_bridge, groq_handler=groq_handler) as (agent, _):
            assert await agent.process_turn("Hola") == "Hecho."
            assert agent.exhausted_models == frozenset()  # a malformed call is not a dead model
            await agent.process_turn("Otra")

        assert models == ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"] * 2

    @pytest.mark.asyncio
    async def test_unexpected_error_text_is_never_returned_for_the_voice(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        async with _agent(
            sample_settings, mock_bridge, generate=RuntimeError("detalle-interno")
        ) as (agent, _):
            reply = await agent.process_turn("Hola")
        assert "detalle-interno" not in reply


class TestGeminiThoughtSignatures:
    @pytest.mark.asyncio
    async def test_function_call_content_is_replayed_with_its_thought_signature(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        """Gemini 3 answers HTTP 400 if a function call comes back without its signature."""
        sample_settings.llm_cascade = ["google:gemini-3.8-flash"]
        model_content = types.Content(
            role="model",
            parts=[
                types.Part(
                    function_call=types.FunctionCall(name="get_tasks_today", args={}),
                    thought_signature=b"SIGNATURE",
                )
            ],
        )
        first = MagicMock()
        first.candidates = [MagicMock(content=model_content)]
        generate = [first, make_gemini_response(text="Tienes Álgebra.")]

        async with _agent(sample_settings, mock_bridge, generate=generate) as (agent, client):
            assert await agent.process_turn("¿Qué tengo?") == "Tienes Álgebra."

        sent = client.models.generate_content.call_args_list[1].kwargs["contents"]
        assert [c.role for c in sent] == ["user", "model", "user"]
        replayed = sent[1]
        assert replayed is model_content
        assert replayed.parts[0].thought_signature == b"SIGNATURE"

    @pytest.mark.asyncio
    async def test_a_gemini_model_taking_over_after_groq_gets_the_tool_exchange_as_text(
        self, cascade_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        """Groq's tool call has no signature: Gemini must see it as text, not as a function call."""
        cascade_settings.llm_cascade = ["groq:openai/gpt-oss-120b", "google:gemini-3.8-flash"]
        mock_bridge.call_tool.return_value = "Álgebra y Física"
        sent: list[list] = []

        def generate(*, model: str, contents, config):
            sent.append(contents)
            return make_gemini_response(text="Tienes Álgebra y Física.")

        def groq_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            if any(m["role"] == "tool" for m in body["messages"]):
                return httpx.Response(
                    429, json={"error": {"message": "Rate limit on tokens per day (TPD)"}}
                )
            call = {"id": "c1", "type": "function", "function": {"name": "get_tasks_today", "arguments": "{}"}}
            return httpx.Response(200, json={"choices": [{"message": {"tool_calls": [call]}}]})

        async with _agent(cascade_settings, mock_bridge, generate=generate, groq_handler=groq_handler) as (
            agent, _
        ):
            assert await agent.process_turn("¿Qué tengo pendiente?") == "Tienes Álgebra y Física."

        (contents,) = sent
        assert [c.role for c in contents] == ["user"]
        texts = [part.text for part in contents[0].parts]
        assert texts[0] == "¿Qué tengo pendiente?"
        assert "get_tasks_today" in texts[1] and "Álgebra y Física" in texts[1]
        assert _function_parts(contents) == []  # nothing for Gemini 3 to validate

    @pytest.mark.asyncio
    async def test_signed_calls_are_not_replayed_to_a_different_gemini_model(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        """The 400 INVALID_ARGUMENT seen live: model A signs a call, A fails, B takes over."""
        sample_settings.llm_cascade = ["google:gemini-3.8-flash", "google:gemini-3.5-flash-lite"]
        mock_bridge.call_tool.return_value = "Álgebra"
        signed = MagicMock()
        signed.candidates = [
            MagicMock(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(name="get_tasks_today", args={}),
                            thought_signature=b"SIGNED-BY-3.8",
                        )
                    ],
                )
            )
        ]
        seen: dict[str, list] = {}
        calls = {"flash": 0}

        def generate(*, model: str, contents, config):
            seen.setdefault(model, []).append(contents)
            if model == "gemini-3.8-flash":
                calls["flash"] += 1
                if calls["flash"] == 1:
                    return signed
                raise _server_error(503)
            return make_gemini_response(text="Tienes Álgebra.")

        with patch("troko_agent.agent.asyncio.sleep", new_callable=AsyncMock):
            async with _agent(sample_settings, mock_bridge, generate=generate) as (agent, _):
                assert await agent.process_turn("¿Qué tengo?") == "Tienes Álgebra."

        (lite_contents,) = seen["gemini-3.5-flash-lite"]
        assert _function_parts(lite_contents) == []
        assert "Álgebra" in lite_contents[0].parts[1].text

    @pytest.mark.asyncio
    async def test_old_turns_are_replayed_natively_only_to_the_model_that_made_them(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        sample_settings.llm_cascade = ["google:gemini-3.8-flash", "google:gemini-3.5-flash-lite"]
        clock = FakeClock()
        signed = MagicMock()
        signed.candidates = [
            MagicMock(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(name="get_tasks_today", args={}),
                            thought_signature=b"SIG",
                        )
                    ],
                )
            )
        ]
        queue = {"gemini-3.8-flash": [signed, make_gemini_response(text="Tienes Álgebra.")]}
        seen: list[tuple[str, list]] = []

        def generate(*, model: str, contents, config):
            seen.append((model, contents))
            if model == "gemini-3.8-flash" and queue["gemini-3.8-flash"]:
                return queue["gemini-3.8-flash"].pop(0)
            if model == "gemini-3.8-flash":
                raise _api_error(429, f"{GENERIC_QUOTA} Please retry in 46s")
            return make_gemini_response(text="Listo.")

        async with _agent(sample_settings, mock_bridge, generate=generate, clock=clock) as (agent, _):
            await agent.process_turn("¿Qué tengo?")  # turn 1: 3.8 calls a tool
            seen.clear()
            await agent.process_turn("Gracias")  # 3.8 is rate limited -> lite takes over

            lite_contents = next(c for m, c in seen if m == "gemini-3.5-flash-lite")
            assert _function_parts(lite_contents) == []  # turn 1 arrives as text
            assert "get_tasks_today" in lite_contents[0].parts[1].text

            clock.now += 120  # 3.8 is back: it can replay its own signed call
            seen.clear()
            queue["gemini-3.8-flash"].append(make_gemini_response(text="De nada."))
            await agent.process_turn("Otra")
            own = next(c for m, c in seen if m == "gemini-3.8-flash")
            assert len(_function_parts(own)) == 2  # function_call (signed) + function_response


class TestToolResultBudget:
    @pytest.mark.asyncio
    async def test_huge_tool_results_are_clipped_before_entering_the_history(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        """Seen live: a 16,500-token vault search got HTTP 413 from Groq's free tier."""
        sample_settings.llm_cascade = ["google:gemini-3.8-flash"]
        mock_bridge.call_tool.return_value = "x" * 20_000
        generate = [
            make_gemini_response(function_calls=[("search_knowledge", {"query": "todo"})]),
            make_gemini_response(text="Encontré muchas notas."),
        ]
        async with _agent(sample_settings, mock_bridge, generate=generate) as (agent, _):
            assert await agent.process_turn("Busca todo") == "Encontré muchas notas."
            (tool_msg,) = [m for m in agent._history if m["role"] == "tool"]

        limit = sample_settings.max_tool_result_chars
        assert tool_msg["content"].startswith("x" * limit)
        assert len(tool_msg["content"]) < limit + 200
        assert "recortado: 14000 caracteres omitidos" in tool_msg["content"]

    def test_short_results_are_untouched_and_zero_disables_the_cap(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        agent = TrokoAgent(sample_settings, mock_bridge)
        assert agent._clip_tool_result("corto") == "corto"

        sample_settings.max_tool_result_chars = 0
        assert agent._clip_tool_result("y" * 50_000) == "y" * 50_000

    def test_default_budget_is_about_1500_tokens(self, sample_settings: Settings) -> None:
        assert sample_settings.max_tool_result_chars == 6000


class TestHistoryIntegrity:
    @pytest.mark.asyncio
    async def test_failure_after_a_tool_ran_keeps_history_valid_for_the_next_turn(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        sample_settings.llm_cascade = ["google:gemini-3.8-flash"]
        first = MagicMock()  # a real Content, as the SDK returns it
        first.candidates = [
            MagicMock(
                content=types.Content(
                    role="model",
                    parts=[types.Part(function_call=types.FunctionCall(name="get_tasks_today", args={}))],
                )
            )
        ]
        generate = [
            first,
            _api_error(401, "API key not valid"),
            make_gemini_response(text="Ya estoy de vuelta."),
        ]
        async with _agent(sample_settings, mock_bridge, generate=generate) as (agent, client):
            assert "no están disponibles" in await agent.process_turn("¿Qué tengo?")
            assert [m["role"] for m in agent._history] == ["user", "assistant", "tool", "assistant"]
            mock_bridge.call_tool.assert_awaited_once()  # the tool result is not lost

            agent._cooldown_until.clear()
            assert await agent.process_turn("¿Sigues?") == "Ya estoy de vuelta."

        sent = client.models.generate_content.call_args_list[2].kwargs["contents"]
        assert [c.role for c in sent] == ["user", "model", "user", "model", "user"]

    def test_window_keeps_a_long_current_turn_whole(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        sample_settings.max_history_messages = 3
        agent = TrokoAgent(sample_settings, mock_bridge)
        call = lambda i: {"role": "assistant", "content": None, "tool_calls": [{"id": i, "name": "t", "args": {}}]}  # noqa: E731
        tool = lambda i: {"role": "tool", "tool_call_id": i, "name": "t", "content": "ok"}  # noqa: E731
        agent._history = [
            {"role": "user", "content": "viejo"},
            {"role": "assistant", "content": "r"},
            {"role": "user", "content": "actual"},
            call("a"), tool("a"), call("b"), tool("b"),  # 5 messages > limit of 3
        ]
        window = agent._windowed_history()

        assert window[0] == {"role": "user", "content": "actual"}
        assert len(window) == 5  # better over the limit than an orphaned tool result


class TestOpenAiToolSchemas:
    def test_gemini_schema_becomes_valid_json_schema_for_groq(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        schema = types.Schema(
            type=types.Type.OBJECT,
            properties={
                "subject": types.Schema(type=types.Type.STRING),
                "session_id": types.Schema(type=types.Type.STRING, nullable=True),
            },
            required=["subject"],
        )
        agent = TrokoAgent(sample_settings, mock_bridge)
        agent._tools = [
            types.Tool(
                function_declarations=[
                    types.FunctionDeclaration(name="save", description="d", parameters=schema)
                ]
            )
        ]
        (tool,) = agent._build_openai_tools()
        params = tool["function"]["parameters"]

        assert tool["type"] == "function"
        assert params["type"] == "object"
        assert params["properties"]["subject"]["type"] == "string"
        assert params["properties"]["session_id"]["type"] == ["string", "null"]
        assert "nullable" not in params["properties"]["session_id"]
        assert params["required"] == ["subject"]
