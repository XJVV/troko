"""Deterministic state machine and Spanish fuzzy/phonetic confirmation resolver."""

from __future__ import annotations

import re
import time
import unicodedata
import uuid
from collections.abc import Callable
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field

from troko_agent.security.confirmation import ConfirmationEngine

from troko_agent.core.events import (
    AgentState,
    ConfirmationRequestEvent,
    ConfirmationResponseEvent,
    EventBus,
    StateChangeEvent,
)

MAX_PENDING_CALLS = 10

_YES_CORE = frozenset(
    "si dale claro confirmo confirmado confirmar hazlo adelante procede proceder "
    "ok okay vale aplica aplicar aplicalo correcto exacto afirmativo acuerdo acepto "
    "aceptar ejecuta ejecutar autorizo hecho".split()
)
_YES_FILLER = frozenset(
    "por favor porfa que gracias ya muy bien esta de eso es asi lo quiero troko "
    "plan el la los las archivo archivos ahora todo".split()
)
_NO_CORE = frozenset(
    "no cancela cancelar cancelalo descarta descartar descartalo para parar deten "
    "detener detente dejalo deja olvidalo olvida aborta abortar anula anular rechazo "
    "rechazar niega nunca jamas stop".split()
)
_NO_FILLER = frozenset(
    "mejor gracias por favor porfa lo quiero hagas apliques muevas borres guardes "
    "troko eso nada ya el la".split()
)
_CONDITIONAL_MODIFIERS = frozenset(
    "pero sino manana despues luego otra otro cambio cambia espera tambien".split()
)


class ConfirmationDecision(StrEnum):
    """Outcome of classifying a user response while AWAITING_CONFIRMATION."""

    APPROVE = "approve"
    REJECT = "reject"
    UNCLEAR = "unclear"


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def _phonetic_es(word: str) -> str:
    """Coarse Spanish phonetic signature robust to common Whisper STT errors."""
    w = word.casefold()
    w = w.replace("qu", "k").replace("ch", "x").replace("ll", "y").replace("rr", "r")
    w = re.sub(r"c([ei])", r"s\1", w)
    w = w.replace("z", "s").replace("v", "b").replace("k", "c").replace("w", "u")
    w = w.replace("h", "")
    # Collapse doubled consecutive letters (e.g. "ss" -> "s").
    w = re.sub(r"(.)\1+", r"\1", w)
    return w


def _damerau_levenshtein(a: str, b: str) -> int:
    """Optimal string alignment distance (handles missing letters & transpositions)."""
    if a == b:
        return 0
    la, lb = len(a), len(b)
    if la == 0:
        return lb
    if lb == 0:
        return la
    dp = [[0] * (lb + 1) for _ in range(la + 1)]
    for i in range(la + 1):
        dp[i][0] = i
    for j in range(lb + 1):
        dp[0][j] = j
    for i in range(1, la + 1):
        for j in range(1, lb + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            best = min(
                dp[i - 1][j] + 1,
                dp[i][j - 1] + 1,
                dp[i - 1][j - 1] + cost,
            )
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                best = min(best, dp[i - 2][j - 2] + cost)
            dp[i][j] = best
    return dp[la][lb]


def _matches_vocab(token: str, vocab: frozenset[str], *, allow_fuzzy: bool = True) -> bool:
    if token in vocab:
        return True
    if not allow_fuzzy or len(token) < 4:
        return False

    token_ph = _phonetic_es(token)
    for target in vocab:
        if len(target) < 4:
            continue
        if token_ph == _phonetic_es(target):
            return True
        max_dist = 2 if len(target) >= 7 and len(token) >= 6 else 1
        if (
            abs(len(token) - len(target)) <= max_dist
            and _damerau_levenshtein(token, target) <= max_dist
        ):
            return True
    return False


def classify_confirmation(text: str) -> ConfirmationDecision:
    """Deterministically classify a spoken/typed reply during AWAITING_CONFIRMATION.

    Handles Whisper STT typos and phonetic variants (e.g. ``"Si aplcar"``,
    ``"confrmo"``, ``"haslo"``, ``"cansela"``) without false-approving conditional
    phrases like ``"si mañana puedo"`` or ``"sí pero en otra carpeta"``.
    """
    tokens = re.findall(r"[a-z]+", _fold(text))
    if not tokens:
        return ConfirmationDecision.UNCLEAR

    has_modifier = any(_matches_vocab(t, _CONDITIONAL_MODIFIERS) for t in tokens)
    has_reject_core = any(_matches_vocab(t, _NO_CORE) for t in tokens)

    # Any conditional/adversative cue ("pero", "mañana", "otra", "después") blocks approval.
    if has_modifier:
        if has_reject_core and len(tokens) <= 6:
            return ConfirmationDecision.REJECT
        return ConfirmationDecision.UNCLEAR

    if has_reject_core:
        # "no", "no, déjalo", "cancela porfa", "no sé" -> never execute destructive action.
        if len(tokens) <= 8:
            return ConfirmationDecision.REJECT
        return ConfirmationDecision.UNCLEAR

    if len(tokens) > 6:
        return ConfirmationDecision.UNCLEAR

    all_yes_words = all(
        _matches_vocab(t, _YES_CORE) or _matches_vocab(t, _YES_FILLER)
        for t in tokens
    )
    has_yes_core = any(_matches_vocab(t, _YES_CORE) for t in tokens)
    if all_yes_words and has_yes_core:
        return ConfirmationDecision.APPROVE

    return ConfirmationDecision.UNCLEAR


class PendingToolCall(BaseModel):
    """One held tool invocation awaiting confirmation."""

    id: str
    name: str
    args: dict[str, Any] = Field(default_factory=dict)
    server: str = ""
    operation_id: str | None = None
    cancel_tool: str | None = None
    cancel_args: dict[str, Any] = Field(default_factory=dict)


class PendingAction(BaseModel):
    """A batch of destructive/draft actions held under one action_id."""

    action_id: str = Field(default_factory=lambda: f"act_{uuid.uuid4().hex}")
    calls: list[PendingToolCall] = Field(default_factory=list)
    prompt_text: str = ""
    risk_level: Literal["low", "medium", "high"] = "medium"
    targets: list[str] = Field(default_factory=list)
    created_at: float = Field(default_factory=time.monotonic)
    arguments_digest: str = ""


def _extract_targets(calls: list[PendingToolCall]) -> list[str]:
    targets: list[str] = []
    for call in calls:
        for key in ("path", "src", "dst", "target", "staging_path", "plan_id"):
            val = call.args.get(key)
            if isinstance(val, str) and val.strip():
                targets.append(val.strip())
                break
        else:
            targets.append(call.name)
    return list(dict.fromkeys(targets))


class AgentStateMachine:
    """Manages AgentState transitions, EventBus notifications, and pending confirmations."""

    def __init__(
        self,
        event_bus: EventBus | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._bus = event_bus or EventBus()
        self._clock = clock
        self._state: AgentState = AgentState.IDLE
        self._pending: PendingAction | None = None

    @property
    def state(self) -> AgentState:
        return self._state

    @property
    def pending(self) -> PendingAction | None:
        return self._pending

    @property
    def has_pending(self) -> bool:
        return self._pending is not None and bool(self._pending.calls)

    @property
    def pending_summary(self) -> list[dict[str, Any]]:
        if not self._pending:
            return []
        return [{"name": c.name, "args": dict(c.args)} for c in self._pending.calls]

    async def transition(
        self,
        new_state: AgentState,
        *,
        detail: str | None = None,
        force: bool = False,
    ) -> None:
        """Transition to *new_state* and emit ``StateChangeEvent``."""
        if self._state == new_state and not force:
            return
        prev = self._state
        self._state = new_state
        await self._bus.publish(StateChangeEvent.from_state(new_state, prev, detail=detail))

    def add_pending_call(
        self,
        call: PendingToolCall,
        *,
        risk_level: Literal["low", "medium", "high"] = "medium",
    ) -> PendingAction:
        """Stage a tool call in the current pending batch (deduplicated, capped)."""
        if self._pending is None:
            self._pending = PendingAction(
                risk_level=risk_level,
                created_at=self._clock(),
            )
        already = any(
            existing.name == call.name and existing.args == call.args
            for existing in self._pending.calls
        )
        if not already and len(self._pending.calls) < MAX_PENDING_CALLS:
            self._pending.calls.append(call)
            self._pending.targets = _extract_targets(self._pending.calls)
        return self._pending

    def remove_pending_call(self, call_id: str) -> None:
        """Remove a held call when its durable operation could not be staged."""
        if self._pending is None:
            return
        self._pending.calls = [call for call in self._pending.calls if call.id != call_id]
        if not self._pending.calls:
            self._pending = None
            return
        self._pending.targets = _extract_targets(self._pending.calls)

    def replace_pending_calls(
        self,
        calls: list[PendingToolCall],
        *,
        risk_level: Literal["low", "medium", "high"] | None = None,
    ) -> PendingAction | None:
        """Update pending batch in-place with a fresh action_id and arguments_digest."""
        if not calls:
            self._pending = None
            return None
        resolved_risk = risk_level or (self._pending.risk_level if self._pending else "medium")
        self._pending = PendingAction(
            calls=list(calls[:MAX_PENDING_CALLS]),
            risk_level=resolved_risk,
            targets=_extract_targets(calls[:MAX_PENDING_CALLS]),
            created_at=self._clock(),
        )
        self._pending.arguments_digest = ConfirmationEngine.digest(
            {"calls": [call.model_dump(mode="json") for call in self._pending.calls]}
        )
        return self._pending

    async def finalize_pending_prompt(self, prompt_text: str) -> PendingAction | None:
        """Enter ``AWAITING_CONFIRMATION`` and emit ``ConfirmationRequestEvent``."""
        if not self.has_pending or self._pending is None:
            return None
        self._pending.prompt_text = prompt_text
        self._pending.targets = _extract_targets(self._pending.calls)
        self._pending.arguments_digest = ConfirmationEngine.digest({
            "calls": [call.model_dump(mode="json") for call in self._pending.calls]
        })
        await self.transition(AgentState.AWAITING_CONFIRMATION)
        await self._bus.publish(
            ConfirmationRequestEvent(
                action_id=self._pending.action_id,
                prompt_text=prompt_text,
                risk_level=self._pending.risk_level,
                targets=list(self._pending.targets),
            )
        )
        return self._pending

    def pop_pending(self) -> PendingAction | None:
        """Atomically take and clear the current pending action."""
        held, self._pending = self._pending, None
        return held

    def clear_pending(self) -> None:
        self._pending = None

    async def record_decision(
        self,
        action_id: str,
        decision: Literal["approve", "reject"],
        source: Literal["voice", "gui", "hardware_button"],
    ) -> None:
        await self._bus.publish(
            ConfirmationResponseEvent(
                action_id=action_id,
                decision=decision,
                source=source,
            )
        )
