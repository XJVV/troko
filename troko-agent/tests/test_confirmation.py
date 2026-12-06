"""Deterministic confirmation barrier & Spanish fuzzy/phonetic matching tests."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from google.genai import types
from troko_agent.agent import TrokoAgent
from troko_agent.core.events import (
    AgentState,
    ConfirmationRequestEvent,
    ConfirmationResponseEvent,
    EventBus,
)
from troko_agent.core.state_machine import (
    ConfirmationDecision,
    classify_confirmation,
)

from tests.conftest import make_gemini_response

DESTRUCTIVE = {"trash_file", "move_file", "apply_organize"}


@pytest.fixture()
def bridge() -> AsyncMock:
    b = AsyncMock()
    b.connect = AsyncMock(return_value=[types.Tool(function_declarations=[])])
    b.close = AsyncMock()
    b.call_tool = AsyncMock(return_value='{"ok": true}')
    b.requires_confirmation = MagicMock(side_effect=lambda name: name in DESTRUCTIVE)
    b.server_for = MagicMock(return_value="pc")
    return b


@pytest.fixture()
def agent(sample_settings, bridge) -> TrokoAgent:
    sample_settings.llm_cascade = ["google:gemini-3.8-flash"]
    bus = EventBus()
    a = TrokoAgent(sample_settings, bridge, event_bus=bus)
    a._cascade._client = MagicMock()
    a._initialized = True
    return a


def script(agent: TrokoAgent, *responses) -> MagicMock:
    agent._cascade._client.models.generate_content.side_effect = list(responses)
    return agent._cascade._client.models.generate_content


def trash(path: str = "~/a.txt"):
    return make_gemini_response(function_calls=[("trash_file", {"path": path})])


class TestClassifyConfirmation:
    @pytest.mark.parametrize(
        "text",
        [
            "sí",
            "Sí.",
            "si",
            "Si aplcar",
            "sí, aplicar",
            "aplicar",
            "aplcar",
            "dale",
            "claro que sí",
            "Sí, por favor",
            "de acuerdo",
            "hazlo",
            "haslo",
            "adelante",
            "OK",
            "okay",
            "vale",
            "confirmo",
            "confrmo",
            "procede",
            "prosed",
            "exacto",
            "sí hazlo ya",
            "por favor, sí",
            "Claro",
            "Sí, claro",
        ],
    )
    def test_clear_and_fuzzy_approvals(self, text: str) -> None:
        assert classify_confirmation(text) == ConfirmationDecision.APPROVE

    @pytest.mark.parametrize(
        "text",
        [
            "no",
            "no, déjalo",
            "No gracias",
            "cancela",
            "cansela",
            "descarta",
            "descartalo",
            "para",
            "mejor no",
            "detente",
            "no sé",
        ],
    )
    def test_clear_and_fuzzy_rejections(self, text: str) -> None:
        assert classify_confirmation(text) == ConfirmationDecision.REJECT

    @pytest.mark.parametrize(
        "text",
        [
            "si mañana puedo",
            "sí pero mejor muévelo",
            "sí pero en otra carpeta",
            "",
            "   ",
            "quiero otra cosa",
            "sí sí sí sí sí sí sí",
            "¿qué hora es?",
            "claro, pero antes dime la hora",
            "hazlo después",
            "ok, y también borra el otro",
        ],
    )
    def test_ambiguous_or_conditional_never_approves(self, text: str) -> None:
        assert classify_confirmation(text) == ConfirmationDecision.UNCLEAR


class TestHolding:
    @pytest.mark.asyncio
    async def test_a_destructive_call_is_held_and_transitions_to_awaiting_confirmation(
        self, agent, bridge
    ) -> None:
        events = []
        agent.event_bus.subscribe("confirmation_request", events.append)
        script(agent, trash(), make_gemini_response(text="¿Mando ~/a.txt a la papelera?"))

        reply = await agent.process_turn("Borra a.txt")

        assert reply == "¿Mando ~/a.txt a la papelera?"
        bridge.call_tool.assert_not_awaited()
        assert agent.state == AgentState.AWAITING_CONFIRMATION
        assert agent.pending_actions == [{"name": "trash_file", "args": {"path": "~/a.txt"}}]
        assert len(events) == 1
        assert isinstance(events[0], ConfirmationRequestEvent)
        assert events[0].targets == ["~/a.txt"]

    @pytest.mark.asyncio
    async def test_safe_tools_still_run_immediately_next_to_a_held_one(
        self, agent, bridge
    ) -> None:
        script(
            agent,
            make_gemini_response(
                function_calls=[("get_tasks_today", {}), ("trash_file", {"path": "~/a.txt"})]
            ),
            make_gemini_response(text="Tienes Álgebra. ¿Mando a.txt a la papelera?"),
        )

        await agent.process_turn("Qué tengo y borra a.txt")

        bridge.call_tool.assert_awaited_once_with("get_tasks_today", {})
        assert [p["name"] for p in agent.pending_actions] == ["trash_file"]

    @pytest.mark.asyncio
    async def test_several_destructive_calls_are_all_held_without_duplicates(
        self, agent, bridge
    ) -> None:
        script(
            agent,
            make_gemini_response(
                function_calls=[
                    ("trash_file", {"path": "~/a.txt"}),
                    ("trash_file", {"path": "~/a.txt"}),
                    ("move_file", {"src": "~/b.txt", "dst": "~/Docs/"}),
                ]
            ),
            make_gemini_response(text="¿Hago las dos cosas?"),
        )

        await agent.process_turn("Haz esas cosas")

        assert [p["name"] for p in agent.pending_actions] == ["trash_file", "move_file"]
        bridge.call_tool.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_number_of_held_actions_is_capped(self, agent, bridge) -> None:
        calls = [("trash_file", {"path": f"~/f{i}.txt"}) for i in range(15)]
        script(
            agent, make_gemini_response(function_calls=calls), make_gemini_response(text="¿Todo?")
        )

        await agent.process_turn("Borra todo")

        assert len(agent.pending_actions) == 10

    @pytest.mark.asyncio
    async def test_a_held_action_is_never_left_unasked(self, agent) -> None:
        script(agent, trash(), make_gemini_response(text="Entendido, me encargo."))

        reply = await agent.process_turn("Borra a.txt")

        assert reply == "Entendido, me encargo. ¿Lo confirmas?"

    @pytest.mark.asyncio
    async def test_a_question_the_model_already_asked_is_left_alone(self, agent) -> None:
        script(agent, trash(), make_gemini_response(text="¿Seguro que lo mando a la papelera?"))

        assert await agent.process_turn("Borra a.txt") == "¿Seguro que lo mando a la papelera?"


class TestDeterministicResolution:
    async def hold(self, agent, path: str = "~/a.txt") -> None:
        script(agent, trash(path), make_gemini_response(text=f"¿Mando {path} a la papelera?"))
        await agent.process_turn(f"Borra {path}")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "answer",
        ["sí", "Si aplcar", "Sí, por favor", "dale", "claro que sí", "hazlo", "confirmo", "procede"],
    )
    async def test_fuzzy_and_exact_yes_runs_deterministically_without_calling_llm(
        self, agent, bridge, answer: str
    ) -> None:
        await self.hold(agent)
        bridge.call_tool.return_value = '{"ok": true, "trashed": "~/a.txt"}'
        generate = agent._cascade._client.models.generate_content
        generate.reset_mock()

        reply = await agent.process_turn(answer)

        assert "papelera" in reply.lower()
        bridge.call_tool.assert_awaited_once_with("trash_file", {"path": "~/a.txt"})
        generate.assert_not_called()  # NEVER re-injected to LLM
        assert agent.pending_actions == []
        assert agent.state == AgentState.IDLE

    @pytest.mark.asyncio
    async def test_propose_organize_followed_by_si_aplcar_never_loops_or_loses_plan_id(
        self, agent, bridge
    ) -> None:
        """Bug #3 regression: Whisper 'Si aplcar' must apply the staged plan, not loop."""
        bridge.call_tool.side_effect = [
            json.dumps({"ok": True, "plan_id": "20261204-124702-954ef5", "total_moves": 3}),
            json.dumps({"ok": True, "plan_id": "20261204-124702-954ef5", "moved": 3}),
        ]
        # Suppose the LLM forgot to invoke apply_organize after propose_organize!
        script(
            agent,
            make_gemini_response(function_calls=[("propose_organize", {"path": "~/Descargas"})]),
            make_gemini_response(text="Tengo un plan para mover 3 archivos. ¿Lo aplico?"),
        )

        r1 = await agent.process_turn("Organiza Descargas")
        assert "¿Lo aplico?" in r1
        assert agent.state == AgentState.AWAITING_CONFIRMATION
        assert agent.pending_actions == [
            {"name": "apply_organize", "args": {"plan_id": "20261204-124702-954ef5"}}
        ]

        generate = agent._cascade._client.models.generate_content
        generate.reset_mock()

        r2 = await agent.process_turn("Si aplcar")
        assert "3 archivos" in r2
        assert "plan_id" not in r2.lower()
        generate.assert_not_called()
        bridge.call_tool.assert_awaited_with(
            "apply_organize", {"plan_id": "20261204-124702-954ef5"}
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("answer", ["no", "cancela", "descarta", "para", "mejor no", "no, déjalo"])
    async def test_rejections_cancel_deterministically_without_calling_llm(
        self, agent, bridge, answer: str
    ) -> None:
        await self.hold(agent)
        generate = agent._cascade._client.models.generate_content
        generate.reset_mock()

        reply = await agent.process_turn(answer)

        assert "cancelada" in reply.lower()
        bridge.call_tool.assert_not_awaited()
        generate.assert_not_called()
        assert agent.pending_actions == []
        assert agent.state == AgentState.IDLE

    @pytest.mark.asyncio
    async def test_rejection_auto_discards_staged_organize_plan(self, agent, bridge) -> None:
        bridge.call_tool.side_effect = [
            json.dumps({"ok": True, "plan_id": "20261204-124702-954ef5", "total_moves": 2}),
            json.dumps({"ok": True, "discarded": True}),
        ]
        script(
            agent,
            make_gemini_response(function_calls=[("propose_organize", {"path": "~/Descargas"})]),
            make_gemini_response(
                function_calls=[("apply_organize", {"plan_id": "20261204-124702-954ef5"})]
            ),
            make_gemini_response(text="¿Aplico el plan?"),
        )
        await agent.process_turn("Organiza Descargas")

        reply = await agent.process_turn("cancela")
        assert "cancelada" in reply.lower()
        bridge.call_tool.assert_awaited_with(
            "discard_organize", {"plan_id": "20261204-124702-954ef5"}
        )

    @pytest.mark.asyncio
    async def test_unrelated_question_cancels_pending_and_yes_later_does_not_resurrect(
        self, agent, bridge
    ) -> None:
        await self.hold(agent)
        script(agent, make_gemini_response(text="Son las tres."))
        r1 = await agent.process_turn("¿qué hora es?")
        assert r1 == "Son las tres."
        assert agent.pending_actions == []

        script(agent, make_gemini_response(text="Perfecto."))
        await agent.process_turn("sí")
        bridge.call_tool.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_conditional_modifier_cancels_pending_without_executing(
        self, agent, bridge
    ) -> None:
        await self.hold(agent)
        generate = agent._cascade._client.models.generate_content
        generate.reset_mock()

        reply = await agent.process_turn("sí pero en otra carpeta")
        assert "cancelé" in reply.lower()
        bridge.call_tool.assert_not_awaited()
        generate.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_confirmation_works_once(self, agent, bridge) -> None:
        await self.hold(agent)
        await agent.process_turn("sí")
        script(agent, make_gemini_response(text="Vale."))
        await agent.process_turn("sí")

        bridge.call_tool.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_all_held_actions_run_in_order_on_a_yes(self, agent, bridge) -> None:
        script(
            agent,
            make_gemini_response(
                function_calls=[
                    ("trash_file", {"path": "~/a.txt"}),
                    ("move_file", {"src": "~/b.txt", "dst": "~/Docs/"}),
                ]
            ),
            make_gemini_response(text="¿Hago las dos?"),
        )
        await agent.process_turn("Haz las dos")

        await agent.process_turn("sí")

        assert [c.args[0] for c in bridge.call_tool.await_args_list] == ["trash_file", "move_file"]

    @pytest.mark.asyncio
    async def test_gui_or_hardware_button_resolve_confirmation_directly(
        self, agent, bridge
    ) -> None:
        responses = []
        agent.event_bus.subscribe("confirmation_response", responses.append)
        await self.hold(agent)
        action_id = agent.state_machine.pending.action_id

        reply = await agent.resolve_confirmation(action_id, "approve", source="hardware_button")

        assert "Acción completada" in reply or "papelera" in reply
        bridge.call_tool.assert_awaited_once_with("trash_file", {"path": "~/a.txt"})
        assert len(responses) == 1
        assert isinstance(responses[0], ConfirmationResponseEvent)
        assert responses[0].source == "hardware_button"
        assert responses[0].decision == "approve"

    @pytest.mark.asyncio
    async def test_held_actions_are_logged_where_the_user_can_see_them(
        self, agent, caplog: pytest.LogCaptureFixture
    ) -> None:
        await self.hold(agent)
        with caplog.at_level("WARNING"):
            await agent.process_turn("sí")

        assert "Ejecutando acción confirmada" in caplog.text
        assert json.dumps({"path": "~/a.txt"}) in caplog.text



@pytest.mark.asyncio
async def test_missing_or_stale_action_id_cannot_approve_pending_action(agent, bridge) -> None:
    resolver = TestDeterministicResolution()
    await resolver.hold(agent)
    action_id = agent.state_machine.pending.action_id

    missing = await agent.resolve_confirmation("", "approve")
    stale = await agent.resolve_confirmation("act_stale", "approve")

    assert "ya no está activa" in missing
    assert "ya no está activa" in stale
    bridge.call_tool.assert_not_awaited()
    assert agent.state_machine.pending.action_id == action_id
    assert agent.state == AgentState.AWAITING_CONFIRMATION

    await agent.resolve_confirmation(action_id, "approve")
    bridge.call_tool.assert_awaited_once_with("trash_file", {"path": "~/a.txt"})



@pytest.mark.asyncio
async def test_expired_confirmation_never_executes_even_if_user_says_yes(agent, bridge) -> None:
    resolver = TestDeterministicResolution()
    await resolver.hold(agent)
    pending = agent.state_machine.pending
    assert pending is not None
    agent._clock = lambda: pending.created_at + 301

    reply = await agent.process_turn("sí")

    assert "expiró" in reply
    bridge.call_tool.assert_not_awaited()
    assert agent.pending_actions == []
    assert agent.state == AgentState.IDLE

@pytest.mark.asyncio
async def test_confirmation_is_invalidated_if_held_arguments_change(agent, bridge) -> None:
    resolver = TestDeterministicResolution()
    await resolver.hold(agent)
    pending = agent.state_machine.pending
    assert pending is not None
    action_id = pending.action_id
    pending.calls[0].args["path"] = "~/different.txt"

    reply = await agent.resolve_confirmation(action_id, "approve")

    assert "dejó de ser válida" in reply
    bridge.call_tool.assert_not_awaited()
    assert agent.state_machine.pending is None
