"""Volume (PipeWire / wpctl) and screen brightness (brightnessctl)."""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Callable
from typing import Any

from mcp_pc_control.config import SystemPolicy
from mcp_pc_control.errors import PlanError

ACTIONS = (
    "volume_get",
    "volume_set",
    "volume_up",
    "volume_down",
    "mute",
    "unmute",
    "toggle_mute",
    "brightness_get",
    "brightness_set",
    "brightness_up",
    "brightness_down",
)
_SINK = "@DEFAULT_AUDIO_SINK@"
_VOLUME = re.compile(r"Volume:\s*([0-9]*\.?[0-9]+)(\s*\[MUTED\])?")
_TIMEOUT = 3


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def _first_line(text: str | None, default: str) -> str:
    lines = (text or "").strip().splitlines()
    return lines[0][:200] if lines else default


def _failed(stderr: str | None, default: str) -> dict[str, Any]:
    return {"ok": False, "status": "error", "error": _first_line(stderr, default)}


def system_control(
    action: str,
    value: int | None,
    policy: SystemPolicy,
    *,
    run: Callable[..., Any] = subprocess.run,
    which: Callable[[str], str | None] = shutil.which,
) -> dict[str, Any]:
    action = (action or "").strip().lower()
    if action not in ACTIONS:
        raise PlanError(f"Acción no válida. Usa una de: {', '.join(ACTIONS)}.")
    if action.endswith(("_set",)) and value is None:
        raise PlanError("Indica el porcentaje (0-100).")
    if value is not None:
        try:
            value = int(value)
        except (TypeError, ValueError) as exc:
            raise PlanError("El valor debe ser un número entero.") from exc

    tool = "wpctl" if action.startswith(("volume", "mute", "unmute", "toggle")) else "brightnessctl"
    if which(tool) is None:
        hint = "WirePlumber/PipeWire" if tool == "wpctl" else "sudo dnf install brightnessctl"
        return {"ok": False, "status": "not_installed", "error": f"Falta {tool} ({hint})."}

    def call(*argv: str) -> subprocess.CompletedProcess[str]:
        return run(list(argv), capture_output=True, text=True, timeout=_TIMEOUT, check=False)

    # ── volume ──────────────────────────────────────────────────────────
    def read_volume() -> tuple[int, bool] | None:
        result = call("wpctl", "get-volume", _SINK)
        match = _VOLUME.search(result.stdout or "") if result.returncode == 0 else None
        if not match:
            return None
        return round(float(match.group(1)) * 100), bool(match.group(2))

    def volume_state() -> dict[str, Any]:
        state = read_volume()
        if state is None:
            return {"ok": False, "status": "error", "error": "No pude leer el volumen."}
        return {"ok": True, "volume_percent": state[0], "muted": state[1]}

    def set_volume(percent: int) -> dict[str, Any]:
        percent = _clamp(percent, 0, policy.max_volume_percent)
        result = call("wpctl", "set-volume", _SINK, f"{percent / 100:.2f}")
        if result.returncode != 0:
            return _failed(result.stderr, "wpctl falló.")
        return volume_state()

    if action == "volume_get":
        return volume_state()
    if action == "volume_set":
        return set_volume(value)  # type: ignore[arg-type]
    if action in ("volume_up", "volume_down"):
        current = read_volume()
        if current is None:
            return {"ok": False, "status": "error", "error": "No pude leer el volumen."}
        step = _clamp(value if value is not None else policy.volume_step_percent, 1, 30)
        return set_volume(current[0] + (step if action == "volume_up" else -step))
    if action in ("mute", "unmute", "toggle_mute"):
        flag = {"mute": "1", "unmute": "0", "toggle_mute": "toggle"}[action]
        result = call("wpctl", "set-mute", _SINK, flag)
        if result.returncode != 0:
            return _failed(result.stderr, "wpctl falló.")
        return volume_state()

    # ── brightness ──────────────────────────────────────────────────────
    def read_brightness() -> int | None:
        result = call("brightnessctl", "-m")
        if result.returncode != 0:
            return None
        lines = (result.stdout or "").strip().splitlines()
        fields = lines[0].split(",") if lines else []
        if len(fields) >= 4 and fields[3].rstrip("%").isdigit():
            return int(fields[3].rstrip("%"))
        return None

    def set_brightness(percent: int) -> dict[str, Any]:
        percent = _clamp(percent, policy.min_brightness_percent, 100)
        result = call("brightnessctl", "set", f"{percent}%")
        if result.returncode != 0:
            return _failed(result.stderr, "brightnessctl falló.")
        now = read_brightness()
        return {"ok": True, "brightness_percent": now if now is not None else percent}

    if action == "brightness_get":
        now = read_brightness()
        if now is None:
            return {"ok": False, "status": "error", "error": "No pude leer el brillo."}
        return {"ok": True, "brightness_percent": now}
    if action == "brightness_set":
        return set_brightness(value)  # type: ignore[arg-type]
    current_b = read_brightness()
    if current_b is None:
        return {"ok": False, "status": "error", "error": "No pude leer el brillo."}
    step_b = _clamp(value if value is not None else policy.brightness_step_percent, 1, 50)
    return set_brightness(current_b + (step_b if action == "brightness_up" else -step_b))
