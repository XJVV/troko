"""TrokoAgent — event-driven orchestrator with deterministic state machine & cascade."""

from __future__ import annotations

import asyncio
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
    ErrorEvent,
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
from troko_agent.llm.canonical_history import (
    CanonicalHistory,
    ToolCallPart,
    wrap_untrusted_tool_output,
)
from troko_agent.llm.cascade import LLMCascade, ProviderCallError
from troko_agent.mcp.contracts import CapabilityRegistry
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
_MODIFICATION_CUES = re.compile(
    r"\b(pero|mejor|cambia|cambiar|corrige|corregir|mueve|mover|quita|quitar|"
    r"excluye|excluir|omite|omitir|carpeta|destino|pertenece|va\s+en|no\s+va|"
    r"en\s+vez|en\s+lugar|academ|python|programacion|cursos)\b"
)
_EXPLICIT_CORRECTION_AFTER_NO = re.compile(
    r"\b(cambia|cambiar|corrige|corregir|mueve|mover|quita|quitar|excluye|excluir|"
    r"omite|omitir|carpeta|destino|pertenece|va\s+en|no\s+va|en\s+vez|en\s+lugar)\b"
)
_EXCLUSION_CUES = re.compile(
    r"\b(quita|quitar|excluye|excluir|omite|omitir|no\s+muevas|no\s+borres|"
    r"no\s+apliques|solo\s+los\s+demas|excepto)\b"
)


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
        elif call_name == "apply_academic_migration" and data:
            moved = int(data.get("moved", 0))
            uncertain = int(data.get("uncertain", 0))
            report = data.get("report_path")
            if uncertain:
                msg = (
                    f"Migración académica parcial: moví {moved} y quedaron {uncertain} "
                    "archivo(s) en estado incierto."
                )
            else:
                msg = f"Listo, migré {moved} archivo{'s' if moved != 1 else ''} a VitaOS."
            if report:
                msg += f" Dejé el informe en {report}."
            ok_messages.append(msg)
        elif call_name == "undo_academic_migration" and data:
            restored = int(data.get("restored", 0))
            pending = int(data.get("pending_restore", 0))
            suffix = "s" if restored != 1 else ""
            if data.get("partial") or pending:
                ok_messages.append(
                    f"Reversión académica parcial: restauré {restored} archivo{suffix}, "
                    f"pero quedan {pending} pendiente(s) por conflicto o error."
                )
            else:
                ok_messages.append(
                    f"Deshice la migración académica y restauré {restored} archivo{suffix}."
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
    _CONTRACT_ERROR_MESSAGE = (
        "No pude ejecutar la herramienta por una incompatibilidad de contrato en la respuesta del modelo."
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
        """Silently return from LISTENING to AWAITING_CONFIRMATION (if pending) or IDLE."""
        if self._state_machine.state in (AgentState.LISTENING, AgentState.TRANSCRIBING):
            pending = self._state_machine.pending
            if pending is not None and pending.calls:
                if self._pending_expired(pending):
                    await self._expire_pending(pending)
                    return
                await self._state_machine.transition(AgentState.AWAITING_CONFIRMATION)
                return
            await self._state_machine.transition(AgentState.IDLE)

    async def _apply_confirmation_decision(
        self,
        pending: PendingAction,
        decision: Literal["approve", "reject"],
        source: Literal["voice", "gui", "hardware_button"],
    ) -> str:
        """Unified deterministic validation, audit, and execution/cancellation path."""
        if self._pending_expired(pending):
            return await self._expire_pending(pending)
        current_digest = ConfirmationEngine.digest(
            {"calls": [call.model_dump(mode="json") for call in pending.calls]}
        )
        if not pending.arguments_digest or current_digest != pending.arguments_digest:
            self._audit_security_event(
                "confirmation_invalidated",
                {"action_id": pending.action_id, "reason": "arguments_changed"},
            )
            self._cancel_staged_operations(pending, reason="arguments_changed")
            self._state_machine.clear_pending()
            await self._state_machine.transition(AgentState.IDLE)
            return "La acción pendiente cambió y la confirmación dejó de ser válida. Vuelve a solicitarla."

        held = self._state_machine.pop_pending()
        assert held is not None
        self._audit_security_event(
            "confirmation_approved" if decision == "approve" else "confirmation_rejected",
            {
                "action_id": held.action_id,
                "source": source,
                "calls": [{"tool": call.name, "arguments": call.args} for call in held.calls],
            },
        )
        await self._state_machine.record_decision(held.action_id, decision, source)

        if decision == "approve":
            return await self._execute_confirmed_batch(held)
        return await self._cancel_pending_batch(held)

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
        current_digest = ConfirmationEngine.digest(
            {"calls": [call.model_dump(mode="json") for call in pending.calls]}
        )
        if not pending.arguments_digest or current_digest != pending.arguments_digest:
            self._audit_security_event(
                "confirmation_invalidated",
                {"action_id": pending.action_id, "reason": "arguments_changed"},
            )
            self._cancel_staged_operations(pending, reason="arguments_changed")
            self._state_machine.clear_pending()
            await self._state_machine.transition(AgentState.IDLE)
            return "La acción pendiente cambió y la confirmación dejó de ser válida. Vuelve a solicitarla."
        if not action_id or action_id != pending.action_id:
            return "Esa confirmación ya no está activa."

        return await self._apply_confirmation_decision(pending, decision, source)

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
                return await self._apply_confirmation_decision(pending, "approve", "voice")

            if decision == ConfirmationDecision.REJECT:
                folded_clean = _fold(cleaned)
                call_names = {normalize_tool_name(c.name) for c in pending.calls}
                is_correction = (
                    (
                        len(pending.calls) > 1
                        or "move_file" in call_names
                        or "apply_academic_migration" in call_names
                    )
                    and (
                        bool(_EXPLICIT_CORRECTION_AFTER_NO.search(folded_clean))
                        or any(self._matches_call_text(c, folded_clean) for c in pending.calls)
                    )
                )
                if is_correction:
                    handled_partial = await self._handle_pending_modification(pending, cleaned)
                    if handled_partial is not None:
                        return handled_partial
                return await self._apply_confirmation_decision(pending, "reject", "voice")

            # UNCLEAR while AWAITING_CONFIRMATION:
            words = cleaned.split()
            if len(words) <= 3 and "?" not in cleaned:
                prompt = "¿Confirmas o cancelas la acción pendiente?"
                await self._bus.publish(
                    AssistantTextEvent(text=prompt, model_used="deterministic", latency_ms=0)
                )
                return prompt

            handled_partial = await self._handle_pending_modification(pending, cleaned)
            if handled_partial is not None:
                return handled_partial

        return await self._run_llm_turn(cleaned)

    @staticmethod
    def _matches_call_text(call: PendingToolCall, folded_text: str) -> bool:
        tokens = set(re.findall(r"[a-z0-9]{2,}", folded_text))
        if not tokens:
            return False
        arg_text = " ".join(str(v) for v in call.args.values() if isinstance(v, str))
        folded_args = _fold(arg_text)
        arg_tokens = set(re.findall(r"[a-z0-9]{2,}", folded_args))
        ext_aliases = {
            "py": ("python",),
            "ipynb": ("python", "notebook", "jupyter"),
            "docx": ("word", "documento"),
            "doc": ("word", "documento"),
            "pptx": ("powerpoint", "presentacion", "diapositiva"),
            "ppt": ("powerpoint", "presentacion", "diapositiva"),
            "md": ("markdown", "nota"),
            "pdf": ("pdf", "documento"),
        }
        for ext, aliases in ext_aliases.items():
            if f".{ext}" in folded_args or ext in arg_tokens:
                arg_tokens.update(aliases)
        return bool((tokens - {"va", "en", "no", "el", "la", "de", "para", "por", "a"}) & arg_tokens)

    async def _handle_pending_modification(
        self, pending: PendingAction, cleaned: str
    ) -> str | None:
        """Handle user corrections to a pending plan/batch without cancelling unaffected items."""
        folded = _fold(cleaned)
        call_names = {normalize_tool_name(c.name) for c in pending.calls}

        # Preserve single-item trash safety guard ("sí pero en otra carpeta" -> cancel cleanly).
        if (
            len(pending.calls) == 1
            and call_names == {"trash_file"}
            and _CONFIRMATORY_WORDS_FOR_MODIFIER.search(folded)
        ):
            held = self._state_machine.pop_pending()
            assert held is not None
            self._cancel_staged_operations(held, reason="user_modified")
            await self._state_machine.record_decision(held.action_id, "reject", "voice")
            await self._discard_held_drafts(held)
            msg = "Cancelé la acción anterior. Dime de nuevo exactamente qué quieres hacer."
            await self._state_machine.transition(AgentState.IDLE)
            await self._bus.publish(
                AssistantTextEvent(text=msg, model_used="deterministic", latency_ms=0)
            )
            return msg

        is_modification = bool(_MODIFICATION_CUES.search(folded))
        if is_modification and "apply_academic_migration" in call_names:
            # Keep staged academic migration plan alive; invalidate only the old apply confirmation.
            held = self._state_machine.pop_pending()
            assert held is not None
            self._cancel_staged_operations(held, reason="plan_modified")
            self._audit_security_event(
                "confirmation_invalidated",
                {"action_id": held.action_id, "reason": "academic_plan_modified"},
            )
            plan_ids = [
                str(c.args.get("plan_id")) for c in held.calls if c.args.get("plan_id")
            ]
            ctx = (
                f"El usuario está corrigiendo el plan de migración académica pendiente "
                f"(plan_id={plan_ids[0] if plan_ids else ''}). Conserva intactos los demás archivos "
                "del plan; usa update_academic_migration para actualizar únicamente los elementos "
                "indicados (o pide aclaración concreta si falta destino) y luego llama a "
                "apply_academic_migration para pedir nueva confirmación."
            )
            return await self._run_llm_turn(cleaned, extra_system_context=ctx)

        if is_modification and (len(pending.calls) > 1 or "move_file" in call_names):
            affected = [c for c in pending.calls if self._matches_call_text(c, folded)]
            if not affected and len(pending.calls) == 1:
                affected = list(pending.calls)
            if not affected and len(pending.calls) > 1:
                prompt = (
                    "Tengo varias acciones pendientes. ¿Qué archivo o elemento concreto quieres "
                    "cambiar o quitar sin cancelar los demás?"
                )
                await self._bus.publish(
                    AssistantTextEvent(text=prompt, model_used="deterministic", latency_ms=0)
                )
                return prompt

            affected_ids = {c.id for c in affected}
            unaffected = [c for c in pending.calls if c.id not in affected_ids]
            # Cancel ONLY affected staged operations; keep unaffected ones intact.
            cancel = getattr(self._bridge, "cancel_operation", None)
            if callable(cancel) and inspect.ismethod(cancel):
                for call in affected:
                    if call.operation_id:
                        cancel(call.operation_id, reason="user_modified")
            for call in affected:
                if call.cancel_tool:
                    try:
                        await self._call_confirmed_tool(
                            call.cancel_tool, dict(call.cancel_args), cleanup=True
                        )
                    except Exception:  # noqa: BLE001
                        logger.warning("Cleanup tool %s failed during partial modify", call.cancel_tool)
            self._audit_security_event(
                "confirmation_partially_updated",
                {
                    "action_id": pending.action_id,
                    "invalidated_calls": [c.name for c in affected],
                    "preserved_count": len(unaffected),
                },
            )

            # Pure exclusion ("quita X" / "no muevas X") without replacing destination.
            if _EXCLUSION_CUES.search(folded) and not re.search(r"\b(a|en|hacia)\b", folded):
                if not unaffected:
                    self._state_machine.clear_pending()
                    await self._state_machine.record_decision(pending.action_id, "reject", "voice")
                    msg = "De acuerdo, cancelé la acción pendiente."
                    await self._state_machine.transition(AgentState.IDLE)
                    await self._bus.publish(
                        AssistantTextEvent(text=msg, model_used="deterministic", latency_ms=0)
                    )
                    return msg
                updated = self._state_machine.replace_pending_calls(unaffected)
                assert updated is not None
                reattach = getattr(self._bridge, "attach_confirmation", None)
                if callable(reattach) and inspect.ismethod(reattach):
                    for c in updated.calls:
                        if c.operation_id:
                            reattach(c.operation_id, updated.action_id)
                targets_str = ", ".join(updated.targets[:5])
                prompt = (
                    f"Quité esa operación y conservé las demás ({targets_str}). "
                    "¿Confirmas ejecutar las restantes?"
                )
                await self._state_machine.finalize_pending_prompt(prompt)
                await self._bus.publish(
                    AssistantTextEvent(text=prompt, model_used="deterministic", latency_ms=0)
                )
                return prompt

            # Replacement/destination update: keep unaffected calls staged and re-plan affected item.
            self._state_machine.replace_pending_calls(unaffected)
            preserved_desc = ", ".join(
                f"{c.name}({json.dumps(c.args, ensure_ascii=False)})" for c in unaffected
            ) or "ninguna"
            affected_desc = ", ".join(
                f"{c.name}({json.dumps(c.args, ensure_ascii=False)})" for c in affected
            )
            ctx = (
                f"El usuario modificó únicamente estas acciones pendientes: {affected_desc}. "
                f"Las siguientes operaciones NO cambiaron y siguen retenidas: {preserved_desc}. "
                "NO repitas ni canceles las operaciones conservadas; genera únicamente la "
                "nueva llamada corregida para la operación modificada (o pide aclaración concreta)."
            )
            return await self._run_llm_turn(cleaned, extra_system_context=ctx)

        # Unrelated utterance while pending -> cancel cleanly and run new turn.
        held = self._state_machine.pop_pending()
        assert held is not None
        self._cancel_staged_operations(held, reason="user_superseded")
        await self._state_machine.record_decision(held.action_id, "reject", "voice")
        await self._discard_held_drafts(held)
        if _CONFIRMATORY_WORDS_FOR_MODIFIER.search(folded):
            msg = "Cancelé la acción anterior. Dime de nuevo exactamente qué quieres hacer."
            await self._state_machine.transition(AgentState.IDLE)
            await self._bus.publish(
                AssistantTextEvent(text=msg, model_used="deterministic", latency_ms=0)
            )
            return msg
        return None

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

    def _requires_confirmation(self, name: str, arguments: dict[str, Any]) -> bool:
        checker = getattr(self._bridge, "requires_confirmation_for_call", None)
        if callable(checker) and inspect.ismethod(checker):
            return bool(checker(name, arguments))
        return bool(self._bridge.requires_confirmation(name))

    def _validate_and_normalize_args(
        self, name: str, arguments: dict[str, Any]
    ) -> tuple[dict[str, Any], str | None]:
        validator = getattr(self._bridge, "validate_call_arguments", None)
        if callable(validator) and inspect.ismethod(validator):
            return validator(name, arguments)
        return dict(arguments), None

    def _recent_history_tool_names(self) -> set[str]:
        names: set[str] = set()
        for msg in self._history.windowed(self._settings.max_history_messages):
            for tc in msg.tool_calls:
                names.add(normalize_tool_name(tc.name))
        return names

    def _maybe_wrap_untrusted(self, tool_name: str, result: str) -> str:
        server_for = getattr(self._bridge, "server_for", None)
        server = server_for(tool_name) if callable(server_for) else ""
        data = _extract_json_dict(result)
        is_untrusted = server == "browser" or (data is not None and data.get("untrusted_content") is True)
        if is_untrusted and not result.startswith("[ERROR]"):
            return wrap_untrusted_tool_output(tool_name, server or "external", result)
        return result

    async def _run_llm_turn(
        self, user_text: str, *, extra_system_context: str | None = None
    ) -> str:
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
            selected_tool_names.update(
                s.exposed_name for s in self._bridge.search_tools(user_text, limit=8)
            )
            selected_tool_names.update(
                name
                for name in self._recent_history_tool_names()
                if name in self._bridge.specs
            )
            selected_tool_names = self._expand_followup_tools(selected_tool_names)
        else:
            tools_arg = self._tools_argument()
        max_iters = max(1, self._settings.max_tool_iterations)
        staged_plans: dict[str, str] = {}
        staged_study_paths: list[str] = []
        handled_plans: set[str] = set()
        handled_study_paths: set[str] = set()
        contract_retries = 0
        max_contract_retries = 2
        turn_extra_context = extra_system_context

        try:
            for _ in range(max_iters):
                exposed_names: frozenset[str] | None = None
                if registry_routing:
                    tools_arg = self._bridge.tool_view(selected_tool_names, include_discovery=True)
                    exposed_names = getattr(
                        tools_arg, "exposed_names", frozenset(selected_tool_names) | {"discover_tools"}
                    )
                await self._state_machine.transition(AgentState.THINKING)
                try:
                    generate_kwargs: dict[str, Any] = {"tools": tools_arg, "allow_tools": True}
                    if turn_extra_context:
                        generate_kwargs["extra_system_context"] = turn_extra_context
                    reply = await self._cascade.generate(self._history, **generate_kwargs)
                except ProviderCallError as exc:
                    if exc.is_contract_error and contract_retries < max_contract_retries:
                        contract_retries += 1
                        self._audit_security_event(
                            "tool_contract_error",
                            {
                                "status_code": exc.status_code,
                                "missing_tool": exc.missing_tool,
                                "error": exc.message[:300],
                                "retry": contract_retries,
                            },
                        )
                        exposed_list = ", ".join(sorted(exposed_names)) if exposed_names else "las expuestas"
                        turn_extra_context = (
                            (extra_system_context + "\n\n" if extra_system_context else "")
                            + f"Error de contrato anterior: {exc.message}. "
                            f"SOLO puedes invocar herramientas presentes en este listado: [{exposed_list}]. "
                            "Si necesitas otra capacidad, llama primero a discover_tools(query=...)."
                        )
                        continue
                    raise

                if reply.tool_calls:
                    await self._state_machine.transition(AgentState.EXECUTING_TOOLS)
                    normalized_calls, any_renamed = self._normalize_tool_calls(reply.tool_calls)
                    validated_calls: list[ToolCallPart] = []
                    call_errors: dict[int, str] = {}
                    for idx, tc in enumerate(normalized_calls):
                        if tc.name == "discover_tools":
                            validated_calls.append(tc)
                            continue
                        if exposed_names is not None and tc.name not in exposed_names:
                            contract_retries += 1
                            self._audit_security_event(
                                "tool_contract_violation",
                                {
                                    "tool": tc.name,
                                    "reason": "tool_not_in_request_tools",
                                    "exposed_tools": sorted(exposed_names),
                                },
                            )
                            call_errors[idx] = (
                                f"[ERROR] La herramienta '{tc.name}' no estaba expuesta en esta solicitud. "
                                f"Disponibles: {', '.join(sorted(exposed_names))}. "
                                "Usa discover_tools(query=...) si necesitas otra."
                            )
                            validated_calls.append(tc)
                            continue
                        norm_args, arg_err = self._validate_and_normalize_args(tc.name, tc.arguments)
                        if arg_err is not None:
                            contract_retries += 1
                            self._audit_security_event(
                                "tool_contract_violation",
                                {"tool": tc.name, "reason": "invalid_arguments", "error": arg_err},
                            )
                            call_errors[idx] = f"[ERROR] {arg_err}"
                            validated_calls.append(tc)
                            continue
                        if norm_args != tc.arguments:
                            any_renamed = True
                            validated_calls.append(tc.model_copy(update={"arguments": norm_args}))
                        else:
                            validated_calls.append(tc)

                    self._history.add_assistant_tool_calls(
                        validated_calls,
                        text=reply.text,
                        provider_model=reply.source,
                        google_raw_content=None if any_renamed else reply.raw_content,
                    )
                    for idx, tc in enumerate(validated_calls):
                        if idx in call_errors:
                            self._history.add_tool_result(
                                tc.id, tc.name, call_errors[idx], is_error=True
                            )
                            continue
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
                            selected_tool_names = self._expand_followup_tools(selected_tool_names)
                            tool_result = json.dumps(
                                {
                                    "query": q,
                                    "tools": [
                                        {
                                            "name": s.exposed_name,
                                            "server": s.server_name,
                                            "description": s.description[:240],
                                        }
                                        for s in found
                                    ],
                                    "new_tools_enabled": [s.exposed_name for s in added],
                                },
                                ensure_ascii=False,
                            )
                            is_err = not bool(found)
                        elif self._requires_confirmation(tc.name, tc.arguments):
                            held = self._hold_call(tc.id, tc.name, tc.arguments)
                            if held:
                                tool_result = self._confirmation_notice(tc.name, tc.arguments)
                                is_err = False
                            else:
                                tool_result = "[ERROR] La política local no permite preparar esta operación."
                                is_err = True
                        else:
                            raw = await self._bridge.call_tool(tc.name, tc.arguments)
                            clipped = self._clip_tool_result(raw)
                            tool_result = self._maybe_wrap_untrusted(tc.name, clipped)
                            is_err = clipped.startswith("[ERROR]")
                            self._track_two_step_drafts(
                                tc.name, clipped, staged_plans, staged_study_paths
                            )

                        self._history.add_tool_result(
                            tc.id, tc.name, tool_result, is_error=is_err
                        )
                    if contract_retries > max_contract_retries:
                        self._history.add_assistant_text(self._CONTRACT_ERROR_MESSAGE)
                        await self._state_machine.transition(AgentState.IDLE)
                        return self._CONTRACT_ERROR_MESSAGE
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
        except asyncio.CancelledError:
            self._history.rollback_failed_turn()
            await self._state_machine.transition(AgentState.IDLE)
            raise
        except ProviderCallError as exc:
            self._history.rollback_failed_turn()
            await self._state_machine.transition(AgentState.ERROR, detail=str(exc))
            logger.error("Turno fallido (%s): %s", exc.status_code, exc.message)
            if exc.is_contract_error:
                msg = self._CONTRACT_ERROR_MESSAGE
                code = "tool_contract_error"
            elif exc.status_code == 429:
                msg = self._QUOTA_EXHAUSTED_MESSAGE
                code = "quota_exhausted"
            else:
                msg = self._UNAVAILABLE_MESSAGE
                code = "provider_unavailable"
            await self._bus.publish(ErrorEvent(code=code, message=msg, recoverable=True))
            await self._state_machine.transition(AgentState.IDLE)
            return msg
        except Exception as exc:  # noqa: BLE001
            self._history.rollback_failed_turn()
            await self._state_machine.transition(AgentState.ERROR, detail=str(exc))
            logger.exception("Error inesperado en el turno")
            await self._bus.publish(
                ErrorEvent(
                    code="unexpected_turn_error",
                    message=self._GENERIC_ERROR_MESSAGE,
                    recoverable=True,
                )
            )
            await self._state_machine.transition(AgentState.IDLE)
            return self._GENERIC_ERROR_MESSAGE

    def _expand_followup_tools(self, selected: set[str]) -> set[str]:
        capabilities = getattr(self._bridge, "capabilities", None)
        if isinstance(capabilities, CapabilityRegistry):
            return capabilities.expand_followups(selected)
        return selected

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
        elif name == "apply_academic_migration" and args.get("plan_id"):
            cancel_tool = "discard_academic_migration"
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
            "high"
            if name in ("trash_file", "apply_organize", "apply_academic_migration", "undo_academic_migration")
            else "medium"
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
