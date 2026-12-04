"""The confirmation barrier: destructive tools are held until the user says yes."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from google.genai import types

from tests.conftest import make_gemini_response
from troko_agent.agent import TrokoAgent, reads_as_yes

DESTRUCTIVE = {"trash_file", "move_file"}


@pytest.fixture()
def bridge() -> AsyncMock:
    b = AsyncMock()
    b.connect = AsyncMock(return_value=[types.Tool(function_declarations=[])])
    b.close = AsyncMock()
    b.call_tool = AsyncMock(return_value='{"ok": true}')
    b.requires_confirmation = MagicMock(side_effect=lambda name: name in DESTRUCTIVE)
    return b


@pytest.fixture()
def agent(sample_settings, bridge) -> TrokoAgent:
    sample_settings.llm_cascade = ["google:gemini-3.8-flash"]
    a = TrokoAgent(sample_settings, bridge)
    a._client = MagicMock()
    a._initialized = True
    return a


def script(agent: TrokoAgent, *responses) -> MagicMock:
    agent._client.models.generate_content.side_effect = list(responses)
    return agent._client.models.generate_content


def trash(path: str = "~/a.txt"):
    return make_gemini_response(function_calls=[("trash_file", {"path": path})])


class TestReadsAsYes:
    @pytest.mark.parametrize(
        "text",
        [
            "sí", "Sí.", "si", "dale", "claro que sí", "Sí, por favor", "de acuerdo", "hazlo",
            "adelante", "OK", "okay", "vale", "confirmo", "sí hazlo ya", "por favor, sí",
            "Claro", "Sí, claro",
        ],
    )  # fmt: skip
    def test_clear_yes(self, text: str) -> None:
        assert reads_as_yes(text)

    @pytest.mark.parametrize(
        "text",
        [
            "no", "no, déjalo", "No gracias", "si mañana puedo", "sí pero mejor muévelo",
            "", "   ", "quiero otra cosa", "sí sí sí sí sí sí sí", "¿qué hora es?", "no sé",
            "claro, pero antes dime la hora", "hazlo después", "ok, y también borra el otro",
        ],
    )  # fmt: skip
    def test_anything_else_is_not_a_yes(self, text: str) -> None:
        assert not reads_as_yes(text)


class TestHolding:
    @pytest.mark.asyncio
    async def test_a_destructive_call_is_held_not_executed(self, agent, bridge) -> None:
        script(agent, trash(), make_gemini_response(text="¿Mando ~/a.txt a la papelera?"))

        reply = await agent.process_turn("Borra a.txt")

        assert reply == "¿Mando ~/a.txt a la papelera?"
        bridge.call_tool.assert_not_awaited()
        assert agent.pending_actions == [{"name": "trash_file", "args": {"path": "~/a.txt"}}]
        (tool_msg,) = [m for m in agent._history if m["role"] == "tool"]
        assert "CONFIRMACIÓN REQUERIDA" in tool_msg["content"]
        assert "NO se ha ejecutado" in tool_msg["content"]

    @pytest.mark.asyncio
    async def test_safe_tools_still_run_immediately_next_to_a_held_one(self, agent, bridge) -> None:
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


class TestAnswering:
    async def hold(self, agent, path: str = "~/a.txt") -> None:
        script(agent, trash(path), make_gemini_response(text=f"¿Mando {path} a la papelera?"))
        await agent.process_turn(f"Borra {path}")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("answer", ["sí", "Sí, por favor", "dale", "claro que sí", "hazlo"])
    async def test_a_yes_runs_the_held_action_with_its_exact_arguments(
        self, agent, bridge, answer: str
    ) -> None:
        await self.hold(agent)
        generate = script(agent, make_gemini_response(text="Listo, está en la papelera."))

        reply = await agent.process_turn(answer)

        assert reply == "Listo, está en la papelera."
        bridge.call_tool.assert_awaited_once_with("trash_file", {"path": "~/a.txt"})
        assert agent.pending_actions == []
        # the model saw the real result before answering
        sent = generate.call_args.kwargs["contents"]
        assert any("trash_file" in part.text for c in sent for part in c.parts if part.text)

    @pytest.mark.asyncio
    async def test_history_stays_well_formed_after_a_confirmed_action(self, agent) -> None:
        await self.hold(agent)
        script(agent, make_gemini_response(text="Hecho."))

        await agent.process_turn("sí")

        assert [m["role"] for m in agent._history] == [
            "user", "assistant", "tool", "assistant",  # the proposal turn
            "user", "assistant", "tool", "assistant",  # "sí" -> confirmed run -> answer
        ]  # fmt: skip

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "answer", ["no", "no, déjalo", "mejor no", "¿qué hora es?", "sí pero en otra carpeta"]
    )
    async def test_anything_but_a_clear_yes_cancels_the_action(
        self, agent, bridge, answer: str
    ) -> None:
        await self.hold(agent)
        script(agent, make_gemini_response(text="De acuerdo."))

        await agent.process_turn(answer)

        bridge.call_tool.assert_not_awaited()
        assert agent.pending_actions == []

    @pytest.mark.asyncio
    async def test_a_yes_later_does_not_resurrect_a_cancelled_action(self, agent, bridge) -> None:
        await self.hold(agent)
        script(agent, make_gemini_response(text="Son las tres."))
        await agent.process_turn("¿qué hora es?")  # the held action expires here
        script(agent, make_gemini_response(text="Perfecto."))

        await agent.process_turn("sí")

        bridge.call_tool.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_confirmation_works_once(self, agent, bridge) -> None:
        await self.hold(agent)
        script(agent, make_gemini_response(text="Hecho."))
        await agent.process_turn("sí")
        script(agent, make_gemini_response(text="Vale."))

        await agent.process_turn("sí")

        bridge.call_tool.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_the_model_cannot_swap_the_arguments_after_the_yes(self, agent, bridge) -> None:
        await self.hold(agent, "~/a.txt")
        script(
            agent,
            trash("~/importante.txt"),  # the model tries a different file in the same turn
            make_gemini_response(text="¿Mando también importante.txt?"),
        )

        await agent.process_turn("sí")

        bridge.call_tool.assert_awaited_once_with("trash_file", {"path": "~/a.txt"})
        assert agent.pending_actions == [
            {"name": "trash_file", "args": {"path": "~/importante.txt"}}
        ]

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
        script(agent, make_gemini_response(text="Hechas."))

        await agent.process_turn("sí")

        assert [c.args[0] for c in bridge.call_tool.await_args_list] == ["trash_file", "move_file"]

    @pytest.mark.asyncio
    async def test_a_yes_with_nothing_held_is_just_a_message(self, agent, bridge) -> None:
        script(agent, make_gemini_response(text="¿Un sí a qué?"))

        await agent.process_turn("sí")

        bridge.call_tool.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_held_actions_are_logged_where_the_user_can_see_them(
        self, agent, caplog: pytest.LogCaptureFixture
    ) -> None:
        await self.hold(agent)
        script(agent, make_gemini_response(text="Hecho."))
        with caplog.at_level("WARNING"):
            await agent.process_turn("sí")

        assert "Ejecutando acción confirmada" in caplog.text
        assert json.dumps({"path": "~/a.txt"}) in caplog.text
