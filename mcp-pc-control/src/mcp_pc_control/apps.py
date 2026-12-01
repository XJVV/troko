"""Launching configured applications by their friendly name."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
from collections.abc import Callable
from typing import Any

from mcp_pc_control.config import AppSpec
from mcp_pc_control.errors import PolicyError
from mcp_pc_control.textutil import normalize_text


def _is_running(process: str, run: Callable[..., Any]) -> bool:
    try:
        result = run(
            ["pgrep", "-x", process],
            capture_output=True,
            check=False,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return False  # no pgrep: better to open it than to refuse
    return result.returncode == 0


def open_app(
    apps: dict[str, AppSpec],
    name: str,
    confirmed: bool = False,
    *,
    popen: Callable[..., Any] = subprocess.Popen,
    run: Callable[..., Any] = subprocess.run,
    which: Callable[[str], str | None] = shutil.which,
) -> dict[str, Any]:
    """Open an app from pc-control.json. The model only picks a name, never a command."""
    wanted = normalize_text(name).strip()
    by_name = {normalize_text(key): key for key in apps}
    key = by_name.get(wanted)
    if key is None:
        available = ", ".join(sorted(apps)) or "ninguna"
        raise PolicyError(f"No tengo configurada la app '{name}'. Apps disponibles: {available}.")

    spec = apps[key]
    if spec.confirm and not confirmed:
        return {
            "ok": True,
            "status": "confirmation_required",
            "app": key,
            "message": (
                f"Pregunta al usuario si quiere abrir {key}; si confirma, "
                "vuelve a llamar con confirmed=true."
            ),
        }

    executable = spec.command[0]
    if which(executable) is None:
        return {
            "ok": False,
            "status": "not_installed",
            "app": key,
            "error": f"No encuentro '{executable}' en esta PC.",
        }

    process = os.path.basename(executable) if spec.process is None else spec.process
    if process and _is_running(process, run):
        return {"ok": True, "status": "already_running", "app": key}

    proc = popen(
        spec.command,
        shell=False,
        start_new_session=True,  # keep running if this server exits
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    threading.Thread(target=proc.wait, daemon=True).start()  # reap it, no zombies
    return {"ok": True, "status": "launched", "app": key}
