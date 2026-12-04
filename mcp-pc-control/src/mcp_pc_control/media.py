"""Media keys for whatever is playing (Spotify, browsers...), through MPRIS / playerctl."""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Callable
from typing import Any

from mcp_pc_control.errors import PlanError

_CONTROL = {
    "play": "play",
    "pause": "pause",
    "play_pause": "play-pause",
    "stop": "stop",
    "next": "next",
    "previous": "previous",
}
ACTIONS = (*_CONTROL, "status", "now_playing", "list_players")
_PLAYER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_FORMAT = "{{status}}\t{{artist}}\t{{title}}\t{{album}}\t{{playerName}}"
_TIMEOUT = 3


def media_control(
    action: str,
    player: str | None = None,
    *,
    run: Callable[..., Any] = subprocess.run,
    which: Callable[[str], str | None] = shutil.which,
) -> dict[str, Any]:
    action = (action or "").strip().lower()
    if action not in ACTIONS:
        raise PlanError(f"Acción no válida. Usa una de: {', '.join(ACTIONS)}.")
    player = (player or "").strip() or None
    if player is not None and not _PLAYER.match(player):
        raise PlanError("Nombre de reproductor no válido.")
    if which("playerctl") is None:
        return {
            "ok": False,
            "status": "not_installed",
            "error": "Falta playerctl (sudo dnf install playerctl).",
        }

    def playerctl(*args: str) -> subprocess.CompletedProcess[str]:
        argv = ["playerctl", *(["-p", player] if player else []), *args]
        return run(argv, capture_output=True, text=True, timeout=_TIMEOUT, check=False)

    def failure(result: subprocess.CompletedProcess[str]) -> dict[str, Any]:
        stderr = (result.stderr or "").strip()
        if "no player" in stderr.lower():
            return {
                "ok": False,
                "status": "no_player",
                "error": "No hay ningún reproductor activo (abre Spotify o un video).",
            }
        message = stderr.splitlines()[0][:200] if stderr else "playerctl falló."
        return {"ok": False, "status": "error", "error": message}

    def now_playing() -> dict[str, Any] | None:
        result = playerctl("metadata", "--format", _FORMAT)
        if result.returncode != 0:
            return None
        fields = (result.stdout or "").rstrip("\n").split("\t") + [""] * 5
        status, artist, title, album, name = fields[:5]
        return {"status": status, "artist": artist, "title": title, "album": album, "player": name}

    if action == "list_players":
        result = playerctl("-l")
        players = [p for p in (result.stdout or "").split() if p]
        return {"ok": True, "players": players}

    if action in ("status", "now_playing"):
        info = now_playing()
        if info is None:
            return failure(playerctl("status"))
        return {"ok": True, **info}

    result = playerctl(_CONTROL[action])
    if result.returncode != 0:
        return failure(result)
    info = now_playing() or {}
    return {"ok": True, "action": action, **info}
