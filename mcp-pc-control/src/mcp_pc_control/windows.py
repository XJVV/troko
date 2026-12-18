"""Window management through explicit desktop utilities (wmctrl, xdotool, hyprctl, swaymsg)."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Callable
from typing import Any

from mcp_pc_control.errors import PlanError

ACTIONS = (
    "list_windows",
    "focus_window",
    "minimize_window",
    "maximize_window",
    "close_window",
)
_TIMEOUT = 3


def _run_tool(
    run: Callable[..., Any], argv: list[str]
) -> subprocess.CompletedProcess[str]:
    return run(argv, capture_output=True, text=True, timeout=_TIMEOUT, check=False)


def _list_wmctrl(run: Callable[..., Any]) -> list[dict[str, str]]:
    res = _run_tool(run, ["wmctrl", "-lp"])
    if res.returncode != 0:
        return []
    windows: list[dict[str, str]] = []
    for line in (res.stdout or "").splitlines():
        parts = line.split(None, 4)
        if len(parts) >= 5:
            windows.append(
                {
                    "id": parts[0],
                    "desktop": parts[1],
                    "pid": parts[2],
                    "host": parts[3],
                    "title": parts[4].strip(),
                }
            )
    return windows


def _list_hyprctl(run: Callable[..., Any]) -> list[dict[str, str]]:
    res = _run_tool(run, ["hyprctl", "clients", "-j"])
    if res.returncode != 0:
        return []
    try:
        items = json.loads(res.stdout or "[]")
    except ValueError:
        return []
    return [
        {
            "id": str(item.get("address", "")),
            "title": str(item.get("title", "")),
            "app": str(item.get("class", "")),
        }
        for item in items
        if isinstance(item, dict)
    ]


def _list_swaymsg(run: Callable[..., Any]) -> list[dict[str, str]]:
    res = _run_tool(run, ["swaymsg", "-t", "get_tree"])
    if res.returncode != 0:
        return []
    try:
        tree = json.loads(res.stdout or "{}")
    except ValueError:
        return []
    out: list[dict[str, str]] = []

    def _walk(node: Any) -> None:
        if not isinstance(node, dict):
            return
        if node.get("type") in ("con", "floating_con") and node.get("name"):
            out.append(
                {
                    "id": str(node.get("id", "")),
                    "title": str(node.get("name", "")),
                    "app": str(node.get("app_id") or ""),
                }
            )
        for child in (*node.get("nodes", ()), *node.get("floating_nodes", ())):
            _walk(child)

    _walk(tree)
    return out


def _detect_backend(which: Callable[[str], str | None]) -> str | None:
    for tool in ("wmctrl", "hyprctl", "swaymsg", "xdotool"):
        if which(tool) is not None:
            return tool
    return None


def window_control(
    action: str,
    target: str | None = None,
    confirmed: bool = False,
    *,
    run: Callable[..., Any] = subprocess.run,
    which: Callable[[str], str | None] = shutil.which,
) -> dict[str, Any]:
    """List, focus, minimize, maximize or close desktop windows without shell execution."""
    act = (action or "").strip().lower()
    if act not in ACTIONS:
        raise PlanError(f"Acción de ventana no válida. Usa: {', '.join(ACTIONS)}.")

    cleaned_target = (target or "").strip() or None
    if act != "list_windows" and cleaned_target is None:
        raise PlanError("Indica el título o ID de la ventana.")
    if cleaned_target and any(ord(ch) < 32 for ch in cleaned_target):
        raise PlanError("El identificador de ventana contiene caracteres no válidos.")

    if act == "close_window" and not confirmed:
        return {
            "ok": False,
            "status": "confirmation_required",
            "action": act,
            "target": cleaned_target,
            "error": "Cerrar una ventana requiere confirmación explícita del usuario.",
        }

    backend = _detect_backend(which)
    if backend is None:
        return {
            "ok": False,
            "status": "not_installed",
            "error": (
                "No hay utilidad de gestión de ventanas compatible instalada "
                "(wmctrl, xdotool, hyprctl o swaymsg)."
            ),
        }

    if act == "list_windows":
        if backend == "wmctrl":
            windows = _list_wmctrl(run)
        elif backend == "hyprctl":
            windows = _list_hyprctl(run)
        elif backend == "swaymsg":
            windows = _list_swaymsg(run)
        else:
            res = _run_tool(run, ["xdotool", "search", "--onlyvisible", "--name", "."])
            ids = [line.strip() for line in (res.stdout or "").splitlines() if line.strip()]
            windows = [{"id": wid, "title": wid} for wid in ids[:50]]
        return {"ok": True, "backend": backend, "count": len(windows), "windows": windows}

    assert cleaned_target is not None
    if backend == "wmctrl":
        if act == "focus_window":
            argv = ["wmctrl", "-a", cleaned_target]
        elif act == "minimize_window":
            if which("xdotool") is None:
                return {
                    "ok": False,
                    "status": "not_installed",
                    "error": "Falta xdotool para minimizar ventanas en X11.",
                }
            res_id = _run_tool(run, ["xdotool", "search", "--name", cleaned_target])
            wids = [w.strip() for w in (res_id.stdout or "").splitlines() if w.strip()]
            if not wids:
                return {
                    "ok": False,
                    "status": "not_found",
                    "error": f"No encontré '{cleaned_target}'.",
                }
            argv = ["xdotool", "windowminimize", wids[0]]
        elif act == "maximize_window":
            argv = ["wmctrl", "-r", cleaned_target, "-b", "add,maximized_vert,maximized_horz"]
        else:
            argv = ["wmctrl", "-c", cleaned_target]
    elif backend == "xdotool":
        res_id = _run_tool(run, ["xdotool", "search", "--name", cleaned_target])
        wids = [w.strip() for w in (res_id.stdout or "").splitlines() if w.strip()]
        if not wids:
            return {"ok": False, "status": "not_found", "error": f"No encontré '{cleaned_target}'."}
        wid = wids[0]
        cmd_map = {
            "focus_window": ["xdotool", "windowactivate", wid],
            "minimize_window": ["xdotool", "windowminimize", wid],
            "maximize_window": ["xdotool", "windowsize", wid, "100%", "100%"],
            "close_window": ["xdotool", "windowclose", wid],
        }
        argv = cmd_map[act]
    elif backend == "hyprctl":
        selector = f"title:{cleaned_target}"
        if act == "focus_window":
            argv = ["hyprctl", "dispatch", "focuswindow", selector]
        elif act == "maximize_window":
            argv = ["hyprctl", "dispatch", "fullscreen", "1"]
        elif act == "close_window":
            argv = ["hyprctl", "dispatch", "closewindow", selector]
        else:
            return {
                "ok": False,
                "status": "unsupported",
                "error": "Hyprland no soporta minimizar directamente vía hyprctl.",
            }
    else:  # swaymsg
        criteria = f'[title="{cleaned_target.replace(chr(34), "")}"]'
        cmd_map = {
            "focus_window": ["swaymsg", criteria, "focus"],
            "minimize_window": ["swaymsg", criteria, "move", "scratchpad"],
            "maximize_window": ["swaymsg", criteria, "fullscreen", "toggle"],
            "close_window": ["swaymsg", criteria, "kill"],
        }
        argv = cmd_map[act]

    res = _run_tool(run, argv)
    if res.returncode != 0:
        msg = (res.stderr or res.stdout or "").strip().splitlines()
        return {
            "ok": False,
            "status": "error",
            "backend": backend,
            "error": msg[0][:200] if msg else f"{backend} falló al ejecutar {act}.",
        }
    return {"ok": True, "backend": backend, "action": act, "target": cleaned_target}
