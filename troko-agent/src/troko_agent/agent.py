"""TrokoAgent — event-driven orchestrator with deterministic state machine & cascade."""

from __future__ import annotations

import json
import inspect
import logging
import re
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal

from troko_agent.core.events import (
    AgentState,
    AssistantTextEvent,
    EventBus,
    TranscriptEvent,
)
from troko_agent.core.state_machine import (
    AgentStateMachine,
    ConfirmationDecision,
    PendingAction,
    PendingToolCall,
    _fold,
    classify_confirmation,
)
from troko_agent.llm.canonical_history import CanonicalHistory, ToolCallPart
from troko_agent.llm.cascade import LLMCascade, ProviderCallError
from troko_agent.mcp.registry import normalize_tool_name
from troko_agent.persistence import SQLiteAgentStore
from troko_agent.security.confirmation import ConfirmationEngine

if TYPE_CHECKING:
    from troko_agent.config import Settings
    from troko_agent.mcp.registry import ToolRegistry

logger = logging.getLogger(__name__)

PENDING_CONFIRMATION_TTL_SECONDS = 300

_SILENCE_SENTINELS = frozenset(
    {
        "user didn't respond yet.",
        "user didn't respond yet",
        "user did not respond yet.",
        "user did not respond yet",
    }
)
_CONFIRMATORY_WORDS_FOR_MODIFIER = re.compile(r"\b(si|ok|okay|vale|claro|hazlo|aplica)\b")


def is_empty_or_silence_marker(text: str | None) -> bool:
    """True for empty inputs or synthetic VAD-timeout strings that must never reach the LLM."""
    if text is None:
        return True
    cleaned = text.strip()
    if not cleaned:
        return True
    return cleaned.casefold() in _SILENCE_SENTINELS


def _extract_json_dict(raw: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        return None


def _summarize_tool_results(results: list[tuple[PendingToolCall, str]]) -> str:
    """Produce a concise, spoken Spanish confirmation from deterministic tool outputs."""
    if not results:
        return "Listo."

    ok_messages: list[str] = []
    errors: list[str] = []
    for call, output in results:
        call_name = normalize_tool_name(call.name)
        data = _extract_json_dict(output)
        if output.startswith("[ERROR]") or (data is not None and data.get("ok") is False):
            err = (data or {}).get("error") or output.removeprefix("[ERROR]").strip()
            errors.append(str(err))
            continue

        if call_name == "move_file" and data and data.get("moved"):
            ok_messages.append(f"Moví {data['moved']}.")
        elif call_name == "trash_file" and data and data.get("trashed"):
            ok_messages.append(f"Mandé {data['trashed']} a la papelera.")
        elif call_name == "apply_organize" and data:
            moved = int(data.get("moved", 0))
            ok_messages.append(
                f"Listo, organicé {moved} archivo{'s' if moved != 1 else ''}."
            )
        elif call_name == "undo_organize" and data:
            restored = int(data.get("restored", 0))
            suffix = "s" if restored != 1 else ""
            ok_messages.append(
                f"Deshice la organización y restauré {restored} archivo{suffix}."
            )
        elif call_name == "undo_file_action" and data and data.get("restored"):
            ok_messages.append(f"Acción deshecha: restauré {data['restored']}.")
        elif call_name == "confirm_study_record" and data:
            ok_messages.append(
                f"Registro de estudio guardado en {data.get('final_path', 'VitaOS')}."
            )
        else:
            ok_messages.append("Acción completada.")

    if errors and not ok_messages:
        return f"No pude completar la acción: {errors[0]}"
    if errors:
        return f"Completé {len(ok_messages)} acciones, pero hubo un error: {errors[0]}"
    if len(ok_messages) == 1:
        return ok_messages[0]
    if all(normalize_tool_name(c.name) == "move_file" for c, _ in results):
        return f"Listo, moví los {len(ok_messages)} archivos."
    if all(normalize_tool_name(c.name) == "trash_file" for c, _ in results):
        return f"Listo, mandé los {len(ok_messages)} elementos a la papelera."
    return " ".join(ok_messages[:3])


class TrokoAgent:
    """Coordinates EventBus, AgentStateMachine, ToolRegistry, CanonicalHistory, and LLMCascade."""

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
        registry: ToolRegistry,
        *,
        event_bus: EventBus | None = None,
        state_machine: AgentStateMachine | None = None,
        cascade: LLMCascade | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._bridge = registry
        registry_bus = getattr(registry, "_bus", None)
        self._bus = event_bus or (
            registry_bus if isinstance(registry_bus, EventBus) else EventBus()
        )
        self._state_machine = state_machine or AgentStateMachine(self._bus, clock=clock)
        self._cascade = cascade or LLMCascade(settings, clock=clock)
        self._clock = clock
        self._store = SQLiteAgentStore(
            settings.agent_db_path,
            max_messages=settings.max_persisted_history_messages,
        )
        self._history = CanonicalHistory(on_change=self._persist_history)
        self._tools: Any = None
        self._initialized = False

    @property
    def event_bus(self) -> EventBus:
        return self._bus

    @property
    def state_machine(self) -> AgentStateMachine:
        return self._state_machine

    @property
    def state(self) -> AgentState:
        return self._state_machine.state

    @property
    def history(self) -> CanonicalHistory:
        return self._history

    @property
    def active_model(self) -> str | None:
        return self._cascade.active_model

    @property
    def pending_actions(self) -> list[dict[str, Any]]:
        return self._state_machine.pending_summary

    @property
    def exhausted_models(self) -> frozenset[str]:
        return self._cascade.exhausted_models

    # ── lifecycle ───────────────────────────────────────────────────────

    def _persist_history(self, messages: list[Any]) -> None:
        """Synchronously commit each canonical history change when storage is active."""
        if self._store.is_open:
            self._store.replace_history(messages)

    async def initialize(self) -> None:
        """Restore durable conversation history, then connect MCP and LLM services."""
        self._store.open()
        try:
            self._history.restore(self._store.load_history())
            self._history.recover_after_restart()
            self._tools = await self._bridge.connect()
            # Pending confirmations are deliberately memory-only. A restart must never
            # turn an old approval into an executable authorization.
            self._state_machine.clear_pending()
            self._cascade.initialize()
            await self._state_machine.transition(AgentState.IDLE, force=True)
            self._initialized = True
        except Exception:
            self._store.close()
            raise

    async def shutdown(self) -> None:
        """Close provider sessions, MCP subprocesses, and the durable journal cleanly."""
        self._initialized = False
        try:
            await self._cascade.shutdown()
        finally:
            try:
                await self._bridge.close()
            finally:
                self._store.close()

    # ── turn & confirmation entry points ────────────────────────────────

    async def handle_silence_timeout(self) -> None:
        """Silently return from LISTENING to IDLE without polluting history or TTS."""
        if self._state_machine.state in (AgentState.LISTENING, AgentState.TRANSCRIBING):
            await self._state_machine.transition(AgentState.IDLE)

    async def resolve_confirmation(
        self,
        action_id: str,
        decision: Literal["approve", "reject"],
        source: Literal["voice", "gui", "hardware_button"] = "gui",
    ) -> str:
        """Resolve an active pending confirmation deterministically (voice/GUI/button)."""
        if not self._initialized:
            return "Hubo un error con el agente: sesión no inicializada."
        pending = self._state_machine.pending
        if pending is None or not pending.calls:
            return "No hay ninguna acción pendiente de confirmación."
        if self._pending_expired(pending):
            return await self._expire_pending(pending)
        current_digest = ConfirmationEngine.digest({
            "calls": [call.model_dump(mode="json") for call in pending.calls]
        })
        if not pending.arguments_digest or current_digest != pending.arguments_digest:
            self._audit_security_event("confirmation_invalidated", {"action_id": pending.action_id, "reason": "arguments_changed"})
            self._cancel_staged_operations(pending, reason="arguments_changed")
            self._state_machine.clear_pending()
            return "La acción pendiente cambió y la confirmación dejó de ser válida. Vuelve a solicitarla."
        if not action_id or action_id != pending.action_id:
            return "Esa confirmación ya no está activa."

        held = self._state_machine.pop_pending()
        assert held is not None
        self._audit_security_event(
            "confirmation_approved" if decision == "approve" else "confirmation_rejected",
            {"action_id": held.action_id, "source": source,
             "calls": [{"tool": call.name, "arguments": call.args} for call in held.calls]},
        )
        await self._state_machine.record_decision(held.action_id, decision, source)

        if decision == "approve":
            return await self._execute_confirmed_batch(held)
        return await self._cancel_pending_batch(held)

    async def process_turn(self, user_text: str) -> str:
        """Process one user utterance or typed line through the state machine & cascade."""
        if not self._initialized:
            return "Hubo un error con el agente: sesión no inicializada."

        # Bug #5 guard: empty inputs or synthetic silence markers never reach history/LLM.
        if is_empty_or_silence_marker(user_text):
            await self.handle_silence_timeout()
            return ""

        cleaned = user_text.strip()
        await self._bus.publish(TranscriptEvent(text=cleaned, is_final=True))

        # Bug #3 deterministic confirmation barrier (AWAITING_CONFIRMATION).
        if self._state_machine.has_pending:
            pending = self._state_machine.pending
            assert pending is not None
            if self._pending_expired(pending):
                return await self._expire_pending(pending)

            decision = classify_confirmation(cleaned)
            if decision == ConfirmationDecision.APPROVE:
                held = self._state_machine.pop_pending()
                assert held is not None
                await self._state_machine.record_decision(held.action_id, "approve", "voice")
                return await self._execute_confirmed_batch(held)

            if decision == ConfirmationDecision.REJECT:
                held = self._state_machine.pop_pending()
                assert held is not None
                await self._state_machine.record_decision(held.action_id, "reject", "voice")
                return await self._cancel_pending_batch(held)

            # UNCLEAR while AWAITING_CONFIRMATION:
            words = cleaned.split()
            if len(words) <= 3 and "?" not in cleaned:
                # Ambiguous short noise/utterance: stay in AWAITING_CONFIRMATION without LLM.
                prompt = "¿Confirmas o cancelas la acción pendiente?"
                await self._bus.publish(
                    AssistantTextEvent(text=prompt, model_used="deterministic", latency_ms=0)
                )
                return prompt

            # Substantive different utterance or conditional ("sí pero en otra carpeta"):
            held = self._state_machine.pop_pending()
            assert held is not None
            await self._state_machine.record_decision(held.action_id, "reject", "voice")
            await self._discard_held_drafts(held)
            if _CONFIRMATORY_WORDS_FOR_MODIFIER.search(_fold(cleaned)):
                msg = "Cancelé la acción anterior. Dime de nuevo exactamente qué quieres hacer."
                await self._state_machine.transition(AgentState.IDLE)
                await self._bus.publish(
                    AssistantTextEvent(text=msg, model_used="deterministic", latency_ms=0)
                )
                return msg
            # Otherwise fall through cleanly as a new unrelated user turn.

        return await self._run_llm_turn(cleaned)

    # ── deterministic confirmation helpers ──────────────────────────────

    def _pending_expired(self, pending: PendingAction) -> bool:
        return self._clock() - pending.created_at >= PENDING_CONFIRMATION_TTL_SECONDS

    async def _expire_pending(self, pending: PendingAction) -> str:
        held = self._state_machine.pop_pending()
        if held is not None:
            logger.warning("⌛ Confirmación %s expiró sin ejecutar acciones", held.action_id)
            self._audit_security_event("confirmation_expired", {"action_id": held.action_id})
            self._cancel_staged_operations(held, reason="confirmation_expired")
            await self._discard_held_drafts(held)
        message = "La confirmación expiró. No ejecuté nada; dime de nuevo si quieres hacerlo."
        await self._state_machine.transition(AgentState.IDLE)
        await self._bus.publish(
            AssistantTextEvent(text=message, model_used="deterministic", latency_ms=0)
        )
        return message

    def _audit_security_event(self, event: str, details: dict[str, Any]) -> None:
        writer = getattr(self._bridge, "audit_event", None)
        if callable(writer) and inspect.ismethod(writer):
            try:
                writer(event, details=details)
            except Exception:  # noqa: BLE001
                logger.warning("Could not persist security audit event %s", event, exc_info=True)

    async def _call_confirmed_tool(self, name: str, arguments: dict[str, Any], *,
                                   operation_id: str | None = None, confirmation_id: str | None = None,
                                   cleanup: bool = False) -> str:
        confirmed_call = getattr(self._bridge, "call_tool_confirmed", None)
        if callable(confirmed_call) and inspect.ismethod(confirmed_call):
            return await confirmed_call(name, arguments, operation_id=operation_id,
                                        confirmation_id=confirmation_id, cleanup=cleanup)
        # Test doubles and compatible bridges without a separate confirmed entry point
        # continue to use their original call_tool contract.
        return await self._bridge.call_tool(name, arguments)

    def _cancel_staged_operations(self, held: PendingAction, *, reason: str) -> None:
        cancel = getattr(self._bridge, "cancel_operation", None)
        if callable(cancel) and inspect.ismethod(cancel):
            for call in held.calls:
                if call.operation_id:
                    cancel(call.operation_id, reason=reason)

    async def _discard_held_drafts(self, held: PendingAction) -> None:
        for call in held.calls:
            if call.cancel_tool:
                try:
                    await self._call_confirmed_tool(call.cancel_tool, dict(call.cancel_args), cleanup=True)
                except Exception:  # noqa: BLE001
                    logger.warning("Cleanup tool %s failed during cancel", call.cancel_tool)

    async def _cancel_pending_batch(self, held: PendingAction) -> str:
        logger.warning("⏹ Acción pendiente cancelada por el usuario")
        self._cancel_staged_operations(held, reason="user_rejected")
        await self._discard_held_drafts(held)
        msg = "De acuerdo, acción cancelada."
        await self._state_machine.transition(AgentState.IDLE)
        await self._bus.publish(
            AssistantTextEvent(text=msg, model_used="deterministic", latency_ms=0)
        )
        return msg

    async def _execute_confirmed_batch(self, held: PendingAction) -> str:
        t0 = self._clock()
        results: list[tuple[PendingToolCall, str]] = []
        try:
            await self._state_machine.transition(AgentState.EXECUTING_TOOLS)
            self._history.add_user("Confirmado por el usuario.")
            self._history.add_assistant_tool_calls(
                [
                    ToolCallPart(id=call.id, name=call.name, arguments=dict(call.args))
                    for call in held.calls
                ],
                provider_model=None,
            )

            for call in held.calls:
                logger.warning("▶ Ejecutando acción confirmada: %s", self._describe(call))
                try:
                    raw = await self._call_confirmed_tool(
                        call.name, dict(call.args), operation_id=call.operation_id,
                        confirmation_id=held.action_id if call.operation_id else None,
                    )
                    clipped = self._clip_tool_result(raw)
                except Exception as exc:  # noqa: BLE001
                    # A failed MCP call must not strand the agent in EXECUTING_TOOLS.
                    # Keep exception details out of user-facing history and speech.
                    logger.exception("Confirmed tool %s failed", call.name)
                    clipped = f"[ERROR] Tool '{call.name}' failed: {type(exc).__name__}"

                is_err = clipped.startswith("[ERROR]")
                self._history.add_tool_result(call.id, call.name, clipped, is_error=is_err)
                results.append((call, clipped))

            summary = _summarize_tool_results(results)
            self._history.add_assistant_text(summary, provider_model="deterministic")
            latency_ms = max(0, int((self._clock() - t0) * 1000))
            await self._bus.publish(
                AssistantTextEvent(
                    text=summary, model_used="deterministic", latency_ms=latency_ms
                )
            )
            return summary
        finally:
            # Also runs on cancellation or unexpected bookkeeping/EventBus failures.
            await self._state_machine.transition(AgentState.IDLE)

    # ── LLM multi-step turn execution ───────────────────────────────────

    async def _run_llm_turn(self, user_text: str) -> str:
        t_turn = self._clock()
        await self._state_machine.transition(AgentState.THINKING)
        self._history.add_user(user_text)

        registry_routing = (
            isinstance(getattr(self._bridge, "specs", None), dict)
            and bool(getattr(self._bridge, "specs", None))
            and callable(getattr(self._bridge, "search_tools", None))
            and callable(getattr(self._bridge, "tool_view", None))
        )
        selected_tool_names: set[str] = set()
        if registry_routing:
            selected_tool_names.update(s.exposed_name for s in self._bridge.search_tools(user_text, limit=6))
        else:
            tools_arg = self._tools_argument()
        max_iters = max(1, self._settings.max_tool_iterations)
        staged_plans: dict[str, str] = {}
        staged_study_paths: list[str] = []
        handled_plans: set[str] = set()
        handled_study_paths: set[str] = set()

        try:
            for _ in range(max_iters):
                if registry_routing:
                    tools_arg = self._bridge.tool_view(selected_tool_names, include_discovery=True)
                await self._state_machine.transition(AgentState.THINKING)
                reply = await self._cascade.generate(
                    self._history, tools=tools_arg, allow_tools=True
                )

                if reply.tool_calls:
                    await self._state_machine.transition(AgentState.EXECUTING_TOOLS)
                    normalized_calls, any_renamed = self._normalize_tool_calls(reply.tool_calls)
                    self._history.add_assistant_tool_calls(
                        normalized_calls,
                        text=reply.text,
                        provider_model=reply.source,
                        google_raw_content=None if any_renamed else reply.raw_content,
                    )
                    for tc in normalized_calls:
                        if tc.name == "apply_organize" and tc.arguments.get("plan_id"):
                            handled_plans.add(str(tc.arguments["plan_id"]))
                        elif tc.name == "discard_organize" and tc.arguments.get("plan_id"):
                            handled_plans.add(str(tc.arguments["plan_id"]))
                        elif tc.name in ("confirm_study_record", "discard_study_record"):
                            sp = tc.arguments.get("staging_path")
                            if sp:
                                handled_study_paths.add(str(sp))

                        if registry_routing and normalize_tool_name(tc.name) == "discover_tools":
                            q = str(tc.arguments.get("query", "")).strip()
                            found = self._bridge.search_tools(q, limit=6)
                            added = [s for s in found if s.exposed_name not in selected_tool_names]
                            selected_tool_names.update(s.exposed_name for s in added)
                            tool_result = json.dumps({"query": q, "tools": [{"name": s.exposed_name, "server": s.server_name, "description": s.description[:240]} for s in found], "new_tools_enabled": [s.exposed_name for s in added]}, ensure_ascii=False)
                            is_err = not bool(found)
                        elif self._bridge.requires_confirmation(tc.name):
                            held = self._hold_call(tc.id, tc.name, tc.arguments)
                            if held:
                                tool_result = self._confirmation_notice(tc.name, tc.arguments)
                                is_err = False
                            else:
                                tool_result = "[ERROR] La política local no permite preparar esta operación."
                                is_err = True
                        else:
                            raw = await self._bridge.call_tool(tc.name, tc.arguments)
                            tool_result = self._clip_tool_result(raw)
                            is_err = tool_result.startswith("[ERROR]")
                            self._track_two_step_drafts(
                                tc.name, tool_result, staged_plans, staged_study_paths
                            )

                        self._history.add_tool_result(
                            tc.id, tc.name, tool_result, is_error=is_err
                        )
                    continue

                # Auto-stage any unconfirmed organize plan or study record draft so the
                # user saying "Sí" in the next turn never loses plan_id or staging_path.
                for plan_id in staged_plans:
                    if plan_id not in handled_plans:
                        self._hold_call(
                            f"auto_org_{plan_id}",
                            "apply_organize",
                            {"plan_id": plan_id},
                        )
                for sp in staged_study_paths:
                    if sp not in handled_study_paths:
                        self._hold_call(
                            f"auto_study_{len(self._state_machine.pending_summary)}",
                            "confirm_study_record",
                            {"staging_path": sp},
                        )

                final_text = (reply.text or "").strip()
                if not final_text:
                    self._history.add_assistant_text("(sin respuesta)", provider_model=reply.source)
                    await self._state_machine.transition(AgentState.IDLE)
                    return "(sin respuesta)"

                if self._state_machine.has_pending:
                    if "?" not in final_text:
                        final_text += " ¿Lo confirmas?"
                    await self._state_machine.finalize_pending_prompt(final_text)
                else:
                    await self._state_machine.transition(AgentState.IDLE)

                latency_ms = max(0, int((self._clock() - t_turn) * 1000))
                self._history.add_assistant_text(final_text, provider_model=reply.source)
                await self._bus.publish(
                    AssistantTextEvent(
                        text=final_text,
                        model_used=reply.source or "",
                        latency_ms=latency_ms,
                    )
                )
                return final_text

            self._history.add_assistant_text("Se alcanzó el límite de llamadas a herramientas.")
            await self._state_machine.transition(AgentState.IDLE)
            return "Se alcanzó el límite de llamadas a herramientas."
        except ProviderCallError as exc:
            self._history.rollback_failed_turn()
            await self._state_machine.transition(AgentState.ERROR, detail=str(exc))
            logger.error("Turno fallido (%s): %s", exc.status_code, exc.message)
            await self._state_machine.transition(AgentState.IDLE)
            if exc.status_code == 429:
                return self._QUOTA_EXHAUSTED_MESSAGE
            return self._UNAVAILABLE_MESSAGE
        except Exception as exc:  # noqa: BLE001
            self._history.rollback_failed_turn()
            await self._state_machine.transition(AgentState.ERROR, detail=str(exc))
            logger.exception("Error inesperado en el turno")
            await self._state_machine.transition(AgentState.IDLE)
            return self._GENERIC_ERROR_MESSAGE

    def _tools_argument(self) -> Any:
        # Prefer ToolRegistry when it has specs (supports compact OpenAI schemas),
        # else fall back to raw self._tools (e.g. unit test mocks).
        specs = getattr(self._bridge, "specs", None)
        if isinstance(specs, dict) and specs:
            return self._bridge
        return self._tools

    @staticmethod
    def _normalize_tool_calls(
        calls: list[ToolCallPart],
    ) -> tuple[list[ToolCallPart], bool]:
        """Strip ``functions/`` prefixes from model-emitted tool calls."""
        any_renamed = False
        normalized: list[ToolCallPart] = []
        for tc in calls:
            clean = normalize_tool_name(tc.name)
            if clean != tc.name:
                any_renamed = True
                normalized.append(tc.model_copy(update={"name": clean}))
            else:
                normalized.append(tc)
        return normalized, any_renamed

    @staticmethod
    def _track_two_step_drafts(
        tool_name: str,
        tool_result: str,
        staged_plans: dict[str, str],
        staged_study_paths: list[str],
    ) -> None:
        data = _extract_json_dict(tool_result)
        if not data:
            return
        if tool_name == "propose_organize" and data.get("plan_id"):
            staged_plans[str(data["plan_id"])] = str(data.get("folder") or "")
        elif tool_name == "save_study_record" and data.get("staging_path"):
            sp = str(data["staging_path"])
            if sp not in staged_study_paths:
                staged_study_paths.append(sp)

    def _describe(self, call: PendingToolCall | Any) -> str:
        name = call.name
        args = getattr(call, "args", None)
        if args is None:
            args = getattr(call, "arguments", {})
        redactor = getattr(self._bridge, "redact_tool_arguments", None)
        if callable(redactor) and inspect.ismethod(redactor):
            args = redactor(name, dict(args))
        return f"{name}({json.dumps(args, ensure_ascii=False)[:300]})"

    def _hold_call(self, call_id: str, name: str, args: dict[str, Any]) -> bool:
        current_pending = self._state_machine.pending
        if current_pending and any(existing.name == name and existing.args == args for existing in current_pending.calls):
            return True
        cancel_tool: str | None = None
        cancel_args: dict[str, Any] = {}
        if name == "apply_organize" and args.get("plan_id"):
            cancel_tool = "discard_organize"
            cancel_args = {"plan_id": args["plan_id"]}
        elif name == "confirm_study_record" and args.get("staging_path"):
            cancel_tool = "discard_study_record"
            cancel_args = {"staging_path": args["staging_path"]}

        authorized = getattr(self._bridge, "is_authorized", None)
        if callable(authorized) and inspect.ismethod(authorized) and not authorized(name):
            self._audit_security_event("confirmation_denied", {"tool": name, "reason": "local_policy"})
            return False

        operation_id: str | None = None
        stage = getattr(self._bridge, "stage_operation", None)
        if callable(stage) and inspect.ismethod(stage):
            operation_id = stage(name, args)
            if not operation_id:
                self._audit_security_event("confirmation_denied", {"tool": name, "reason": "operation_staging_failed"})
                return False

        server_for = getattr(self._bridge, "server_for", None)
        server = server_for(name) if callable(server_for) else ""
        pending_call = PendingToolCall(
            id=call_id,
            name=name,
            args=dict(args),
            server=server,
            operation_id=operation_id,
            cancel_tool=cancel_tool,
            cancel_args=cancel_args,
        )
        risk: Literal["low", "medium", "high"] = (
            "high" if name in ("trash_file", "apply_organize") else "medium"
        )
        pending = self._state_machine.add_pending_call(pending_call, risk_level=risk)
        was_added = any(existing.id == call_id for existing in pending.calls)
        if operation_id:
            if was_added:
                attach = getattr(self._bridge, "attach_confirmation", None)
                if callable(attach) and inspect.ismethod(attach):
                    try:
                        attach(operation_id, pending.action_id)
                    except Exception:  # noqa: BLE001
                        self._state_machine.remove_pending_call(call_id)
                        cancel = getattr(self._bridge, "cancel_operation", None)
                        if callable(cancel) and inspect.ismethod(cancel):
                            cancel(operation_id, reason="confirmation_attach_failed")
                        return False
            else:
                cancel = getattr(self._bridge, "cancel_operation", None)
                if callable(cancel) and inspect.ismethod(cancel):
                    cancel(operation_id, reason="pending_limit")
        self._audit_security_event("confirmation_requested", {"action_id": pending.action_id, "tool": name, "arguments": args})
        logger.warning("⏸ Pendiente de confirmación: %s", self._describe(pending_call))
        return was_added

    @staticmethod
    def _confirmation_notice(name: str, args: dict[str, Any]) -> str:
        desc = f"{name}({json.dumps(args, ensure_ascii=False)[:300]})"
        return (
            f"[CONFIRMACIÓN REQUERIDA] {desc} NO se ha ejecutado todavía. "
            "Pregunta al usuario en una sola frase qué se va a hacer y si lo confirma "
            "(sin mencionar IDs internos). El sistema lo ejecutará si responde que sí; "
            "no vuelvas a llamar a la herramienta."
        )

    def _clip_tool_result(self, text: str) -> str:
        limit = self._settings.max_tool_result_chars
        if limit <= 0 or len(text) <= limit:
            return text
        omitted = len(text) - limit
        return (
            f"{text[:limit]}\n[... recortado: {omitted} caracteres omitidos. "
            "Pide algo más específico si necesitas el resto.]"
        )
