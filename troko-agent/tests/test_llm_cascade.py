"""Tests for Troko's canonical history, multi-provider LLM cascade, TPM & fallback."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from google.genai import errors as genai_errors
from google.genai import types
from troko_agent.agent import TrokoAgent
from troko_agent.config import DEFAULT_LLM_CASCADE, ConfigError, Settings
from troko_agent.llm.canonical_history import (
    CanonicalHistory,
    ToolCallPart,
    to_google_contents,
    to_groq_messages,
)
from troko_agent.llm.cascade import _gemini_tools_to_openai

from tests.conftest import make_gemini_response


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
    bridge.server_for = MagicMock(return_value="vitaos")
    return bridge


def _api_error(code: int, message: str = "rate limit") -> genai_errors.APIError:
    return genai_errors.APIError(
        code, {"error": {"code": code, "message": message, "status": "RESOURCE_EXHAUSTED"}}
    )


class TestCascadeConfig:
    def test_default_cascade_prioritizes_stable_fast_routes_and_ends_with_gemma4(
        self, cascade_settings: Settings
    ) -> None:
        resolved = [c.key for c in cascade_settings.resolve_llm_cascade()]
        assert "google:gemini-3.5-flash-lite" not in resolved
        assert resolved == [
            "groq:openai/gpt-oss-120b",
            "google:gemini-3.1-flash-lite",
            "google:gemini-2.5-flash-lite",
            "groq:qwen/qwen3.8-27b",
            "google:gemma-4-31b-it",
        ]

    def test_skips_groq_when_groq_api_key_is_absent(self, sample_settings: Settings) -> None:
        assert sample_settings.groq_api_key is None
        resolved = [c.key for c in sample_settings.resolve_llm_cascade()]
        assert all(not key.startswith("groq:") for key in resolved)
        assert resolved[0] == "google:gemini-3.1-flash-lite"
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


class TestCanonicalHistorySerializers:
    def test_groq_messages_clips_historical_tool_outputs_and_drops_orphans(self) -> None:
        h = CanonicalHistory()
        h.add_user("Turno 1")
        h.add_assistant_tool_calls(
            [ToolCallPart(id="c1", name="read_note", arguments={"path": "a.md"})],
            provider_model="groq:openai/gpt-oss-120b",
        )
        h.add_tool_result("c1", "read_note", "Z" * 2000)
        h.add_assistant_text("Resumen 1", provider_model="groq:openai/gpt-oss-120b")
        h.add_user("Turno 2")
        h.add_assistant_tool_calls(
            [ToolCallPart(id="c2", name="read_note", arguments={"path": "b.md"})],
            provider_model="groq:openai/gpt-oss-120b",
        )
        h.add_tool_result("c2", "read_note", "W" * 1500)

        groq_msgs = to_groq_messages(
            h.messages, "Eres Troko", max_historical_tool_chars=200
        )
        tool_msgs = [m for m in groq_msgs if m["role"] == "tool"]
        assert len(tool_msgs[0]["content"]) < 250  # historical turn clipped
        assert len(tool_msgs[1]["content"]) == 1500  # current turn kept intact

    def test_google_contents_enforces_alternating_roles_after_groq_tools(self) -> None:
        """Bug #4: Groq tool exchanges + dangling user turns never break Gemini turn order."""
        h = CanonicalHistory()
        h.add_user("Lee Architecture.md")
        h.add_assistant_tool_calls(
            [ToolCallPart(id="g1", name="read_note", arguments={"path": "Architecture.md"})],
            provider_model="groq:openai/gpt-oss-120b",
        )
        h.add_tool_result("g1", "read_note", "# Arch")
        h.add_user("Y mueve E.T.pdf a 05 References")  # consecutive user before model reply

        contents = to_google_contents(h.messages, "gemini-3.5-flash-lite")
        roles = [c.role for c in contents]
        assert roles[0] == "user"
        assert all(roles[i] != roles[i + 1] for i in range(len(roles) - 1))
        assert all(part.text for c in contents for part in c.parts if part.text is not None)


class TestCascadeRuntime:
    @pytest.mark.asyncio
    async def test_rotates_horizontally_on_daily_429_and_remembers_exhaustion(
        self, cascade_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        cascade_settings.llm_cascade = ["google:gemini-3.8-flash", "google:gemini-3.6-flash"]
        with patch("troko_agent.llm.cascade.genai.Client") as mock_client_cls:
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

        with patch("troko_agent.llm.cascade.genai.Client") as mock_client_cls:
            mock_client = MagicMock()
            mock_client.models.generate_content.side_effect = _api_error(
                429, "Quota exceeded PerDay"
            )
            mock_client_cls.return_value = mock_client

            agent = TrokoAgent(cascade_settings, mock_bridge)
            await agent.initialize()
            assert agent._cascade._http is not None
            await agent._cascade._http.aclose()
            agent._cascade._http = httpx.AsyncClient(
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
    async def test_proactive_tpm_protection_rotates_before_exceeding_groq_8k_limit(
        self, cascade_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        cascade_settings.llm_cascade = [
            "groq:openai/gpt-oss-120b",
            "google:gemini-3.5-flash-lite",
        ]
        cascade_settings.groq_tpm_limit = 5000
        seen_providers: list[str] = []

        def groq_handler(request: httpx.Request) -> httpx.Response:
            seen_providers.append("groq")
            return httpx.Response(
                200,
                json={
                    "usage": {"total_tokens": 4800},
                    "choices": [{"message": {"content": "Primera."}}],
                },
            )

        def google_gen(*, model: str, contents, config):
            seen_providers.append("google")
            return make_gemini_response(text="Segunda desde Gemini.")

        async with _agent(
            cascade_settings, mock_bridge, generate=google_gen, groq_handler=groq_handler
        ) as (agent, _):
            assert await agent.process_turn("Uno") == "Primera."
            # Rolling 60s window now holds 4800 tokens; next turn rotates proactively to Gemini!
            assert await agent.process_turn("Dos") == "Segunda desde Gemini."

        assert seen_providers == ["groq", "google"]

    @pytest.mark.asyncio
    async def test_gemma4_omits_thinking_config(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        sample_settings.llm_cascade = ["google:gemma-4-31b-it"]
        with patch("troko_agent.llm.cascade.genai.Client") as mock_client_cls:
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
        h = agent.history
        h.add_user("Turno 1")
        h.add_assistant_text("Resp 1")
        h.add_user("Turno 2")
        h.add_assistant_tool_calls([ToolCallPart(id="c1", name="get_tasks_today")])
        h.add_tool_result("c1", "get_tasks_today", "OK")
        h.add_assistant_text("Listo.")

        trimmed = h.windowed(sample_settings.max_history_messages)
        assert trimmed[0].role == "user"
        assert trimmed[0].content == "Turno 2"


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
    with patch("troko_agent.llm.cascade.genai.Client") as client_cls:
        client = MagicMock()
        client_cls.return_value = client
        if generate is not None:
            client.models.generate_content.side_effect = generate
        agent = TrokoAgent(settings, bridge, **({"clock": clock} if clock else {}))
        await agent.initialize()
    if groq_handler is not None:
        await agent._cascade._http.aclose()
        agent._cascade._http = httpx.AsyncClient(
            base_url=settings.groq_base_url, transport=httpx.MockTransport(groq_handler)
        )
    try:
        yield agent, client
    finally:
        await agent.shutdown()


def _function_parts(contents: list) -> list:
    return [
        part
        for content in contents
        for part in content.parts
        if getattr(part, "function_call", None) is not None
        or getattr(part, "function_response", None) is not None
    ]


def _recorder(models: list[str], failing: dict[str, Exception]):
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
        sample_settings.llm_cascade = TWO_MODELS
        clock, models = FakeClock(), []
        generate = _recorder(models, {"gemini-3.8-flash": _api_error(429, GENERIC_QUOTA)})

        with patch("troko_agent.llm.cascade.asyncio.sleep", new_callable=AsyncMock):
            async with _agent(sample_settings, mock_bridge, generate=generate, clock=clock) as (
                agent,
                _,
            ):
                assert await agent.process_turn("Hola") == "ok gemini-3.6-flash"
                assert "google:gemini-3.8-flash" in agent.exhausted_models

                clock.now += 30
                models.clear()
                await agent.process_turn("Otra")
                assert models == ["gemini-3.6-flash"]

                clock.now += 40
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
            agent,
            _,
        ):
            await agent.process_turn("Hola")
            assert models == ["gemini-3.8-flash", "gemini-3.6-flash"]

            clock.now += 30 * 60
            models.clear()
            await agent.process_turn("Otra")
            assert models == ["gemini-3.6-flash"]

            clock.now += 31 * 60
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

        with patch("troko_agent.llm.cascade.asyncio.sleep", new_callable=AsyncMock) as sleep:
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

        with patch("troko_agent.llm.cascade.asyncio.sleep", new_callable=AsyncMock) as sleep:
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
            agent,
            _,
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

        with patch("troko_agent.llm.cascade.asyncio.sleep", new_callable=AsyncMock) as sleep:
            async with _agent(sample_settings, mock_bridge, generate=generate, clock=clock) as (
                agent,
                _,
            ):
                assert await agent.process_turn("Hola") == "ok gemini-3.6-flash"

                assert models == ["gemini-3.8-flash"] * 3 + ["gemini-3.6-flash"]
                assert [c.args[0] for c in sleep.await_args_list] == [1.0, 2.0]

                models.clear()
                await agent.process_turn("Otra")
                assert models == ["gemini-3.6-flash"]

                clock.now += 181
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

        with patch("troko_agent.llm.cascade.asyncio.sleep", new_callable=AsyncMock):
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
            agent,
            _,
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
                    json={
                        "error": {"message": "Failed to call a function", "code": "tool_use_failed"}
                    },
                )
            return httpx.Response(200, json={"choices": [{"message": {"content": "Hecho."}}]})

        async with _agent(cascade_settings, mock_bridge, groq_handler=groq_handler) as (agent, _):
            assert await agent.process_turn("Hola") == "Hecho."
            assert agent.exhausted_models == frozenset()
            await agent.process_turn("Otra")

        assert models == ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"] * 2

    @pytest.mark.asyncio
    async def test_google_400_invalid_argument_sets_long_cooldown_for_multi_step_turn(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        sample_settings.llm_cascade = ["google:gemma-4-31b-it", "google:gemini-2.5-flash-lite"]
        clock = FakeClock()
        called: list[str] = []
        fallback_step = {"n": 0}

        def generate(*, model: str, contents, config):
            called.append(model)
            if model == "gemma-4-31b-it":
                raise genai_errors.ClientError(
                    400,
                    {
                        "error": {
                            "code": 400,
                            "message": "Developer instruction is not enabled for models/gemma-4-31b-it",
                            "status": "INVALID_ARGUMENT",
                        }
                    },
                )
            fallback_step["n"] += 1
            if fallback_step["n"] <= 8:
                return make_gemini_response(function_calls=[("get_tasks_today", {})])
            return make_gemini_response(text="Completé los 8 pasos.")

        async with _agent(sample_settings, mock_bridge, generate=generate, clock=clock) as (
            agent,
            _,
        ):
            reply = await agent.process_turn("Ejecuta 8 consultas")
            assert reply == "Completé los 8 pasos."
            # Failing model was tried ONCE, not 8 times across the 8 tool iterations.
            assert called.count("gemma-4-31b-it") == 1
            assert called.count("gemini-2.5-flash-lite") == 9
            assert "google:gemma-4-31b-it" in agent.exhausted_models

            # Still in 300s cooldown after 299s.
            clock.now += 299
            called.clear()
            fallback_step["n"] = 8
            assert await agent.process_turn("Otra") == "Completé los 8 pasos."
            assert called == ["gemini-2.5-flash-lite"]

            # Recovers after >300s.
            clock.now += 2
            called.clear()
            fallback_step["n"] = 8
            await agent.process_turn("Después")
            assert called == ["gemma-4-31b-it", "gemini-2.5-flash-lite"]

    @pytest.mark.asyncio
    async def test_groq_non_tool_400_sets_long_cooldown_without_retrying(
        self, cascade_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        cascade_settings.llm_cascade = ["groq:qwen/qwen3.8-27b", "groq:openai/gpt-oss-120b"]
        clock = FakeClock()
        models: list[str] = []

        def groq_handler(request: httpx.Request) -> httpx.Response:
            model = json.loads(request.content)["model"]
            models.append(model)
            if model == "qwen/qwen3.8-27b":
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "message": "Invalid argument: reasoning_effort unsupported",
                            "code": "invalid_request_error",
                        }
                    },
                )
            return httpx.Response(200, json={"choices": [{"message": {"content": "Listo."}}]})

        async with _agent(
            cascade_settings, mock_bridge, groq_handler=groq_handler, clock=clock
        ) as (agent, _):
            assert await agent.process_turn("Hola") == "Listo."
            assert "groq:qwen/qwen3.8-27b" in agent.exhausted_models
            models.clear()
            assert await agent.process_turn("Siguiente") == "Listo."
            assert models == ["openai/gpt-oss-120b"]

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
        """Bug #4: Groq hits 8K TPM mid-turn -> Gemini fallback receives valid plain text."""
        cascade_settings.llm_cascade = ["groq:openai/gpt-oss-120b", "google:gemini-3.5-flash-lite"]
        mock_bridge.call_tool.return_value = "Álgebra y Física"
        sent: list[list] = []

        def generate(*, model: str, contents, config):
            sent.append(contents)
            return make_gemini_response(text="Tienes Álgebra y Física.")

        def groq_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            if any(m["role"] == "tool" for m in body["messages"]):
                return httpx.Response(
                    429, json={"error": {"message": "Rate limit on tokens per minute (TPM)"}}
                )
            call = {
                "id": "c1",
                "type": "function",
                "function": {"name": "get_tasks_today", "arguments": "{}"},
            }
            return httpx.Response(200, json={"choices": [{"message": {"tool_calls": [call]}}]})

        async with _agent(
            cascade_settings, mock_bridge, generate=generate, groq_handler=groq_handler
        ) as (agent, _):
            assert await agent.process_turn("¿Qué tengo pendiente?") == "Tienes Álgebra y Física."

        (contents,) = sent
        assert [c.role for c in contents] == ["user"]
        texts = [part.text for part in contents[0].parts]
        assert texts[0] == "¿Qué tengo pendiente?"
        assert "get_tasks_today" in texts[1] and "Álgebra y Física" in texts[1]
        assert _function_parts(contents) == []

    @pytest.mark.asyncio
    async def test_signed_calls_are_not_replayed_to_a_different_gemini_model(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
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

        with patch("troko_agent.llm.cascade.asyncio.sleep", new_callable=AsyncMock):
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

        async with _agent(sample_settings, mock_bridge, generate=generate, clock=clock) as (
            agent,
            _,
        ):
            await agent.process_turn("¿Qué tengo?")
            seen.clear()
            await agent.process_turn("Gracias")

            lite_contents = next(c for m, c in seen if m == "gemini-3.5-flash-lite")
            assert _function_parts(lite_contents) == []
            assert "get_tasks_today" in lite_contents[0].parts[1].text

            clock.now += 120
            seen.clear()
            queue["gemini-3.8-flash"].append(make_gemini_response(text="De nada."))
            await agent.process_turn("Otra")
            own = next(c for m, c in seen if m == "gemini-3.8-flash")
            assert len(_function_parts(own)) == 2


class TestToolResultBudget:
    @pytest.mark.asyncio
    async def test_huge_tool_results_are_clipped_before_entering_the_history(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        sample_settings.llm_cascade = ["google:gemini-3.8-flash"]
        mock_bridge.call_tool.return_value = "x" * 20_000
        generate = [
            make_gemini_response(function_calls=[("search_knowledge", {"query": "todo"})]),
            make_gemini_response(text="Encontré muchas notas."),
        ]
        async with _agent(sample_settings, mock_bridge, generate=generate) as (agent, _):
            assert await agent.process_turn("Busca todo") == "Encontré muchas notas."
            (tool_msg,) = [m for m in agent.history.messages if m.role == "tool"]

        limit = sample_settings.max_tool_result_chars
        assert tool_msg.content is not None
        assert tool_msg.content.startswith("x" * limit)
        assert len(tool_msg.content) < limit + 200
        assert f"recortado: {20_000 - limit} caracteres omitidos" in tool_msg.content

    def test_short_results_are_untouched_and_zero_disables_the_cap(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        agent = TrokoAgent(sample_settings, mock_bridge)
        assert agent._clip_tool_result("corto") == "corto"

        sample_settings.max_tool_result_chars = 0
        assert agent._clip_tool_result("y" * 50_000) == "y" * 50_000

    def test_default_budget_fits_groq_tpm_ceiling(self, sample_settings: Settings) -> None:
        assert sample_settings.max_tool_result_chars == 3500


class TestHistoryIntegrity:
    @pytest.mark.asyncio
    async def test_failure_after_a_tool_ran_keeps_history_valid_for_the_next_turn(
        self, sample_settings: Settings, mock_bridge: MagicMock
    ) -> None:
        sample_settings.llm_cascade = ["google:gemini-3.8-flash"]
        first = MagicMock()
        first.candidates = [
            MagicMock(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(function_call=types.FunctionCall(name="get_tasks_today", args={}))
                    ],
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
            assert [m.role for m in agent.history.messages] == [
                "user",
                "assistant",
                "tool",
                "assistant",
            ]
            mock_bridge.call_tool.assert_awaited_once()

            agent._cascade.clear_cooldowns()
            assert await agent.process_turn("¿Sigues?") == "Ya estoy de vuelta."

        sent = client.models.generate_content.call_args_list[2].kwargs["contents"]
        assert [c.role for c in sent] == ["user", "model", "user", "model", "user"]

    def test_window_keeps_a_long_current_turn_whole(self) -> None:
        h = CanonicalHistory()
        h.add_user("viejo")
        h.add_assistant_text("r")
        h.add_user("actual")
        h.add_assistant_tool_calls([ToolCallPart(id="a", name="t")])
        h.add_tool_result("a", "t", "ok")
        h.add_assistant_tool_calls([ToolCallPart(id="b", name="t")])
        h.add_tool_result("b", "t", "ok")

        window = h.windowed(3)
        assert window[0].role == "user"
        assert window[0].content == "actual"
        assert len(window) == 5


class TestOpenAiToolSchemas:
    def test_gemini_schema_becomes_valid_json_schema_for_groq(self) -> None:
        schema = types.Schema(
            type=types.Type.OBJECT,
            properties={
                "subject": types.Schema(type=types.Type.STRING),
                "session_id": types.Schema(type=types.Type.STRING, nullable=True),
            },
            required=["subject"],
        )
        tools = [
            types.Tool(
                function_declarations=[
                    types.FunctionDeclaration(name="save", description="d", parameters=schema)
                ]
            )
        ]
        (tool,) = _gemini_tools_to_openai(tools)
        params = tool["function"]["parameters"]

        assert tool["type"] == "function"
        assert params["type"] == "object"
        assert params["properties"]["subject"]["type"] == "string"
        assert params["properties"]["session_id"]["type"] == ["string", "null"]
        assert "nullable" not in params["properties"]["session_id"]
        assert params["required"] == ["subject"]
