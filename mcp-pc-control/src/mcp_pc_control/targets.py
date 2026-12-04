"""``open_target``: open an app, a file/folder or a URI the way a person would."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

from mcp_pc_control.apps import open_app as open_alias
from mcp_pc_control.config import AppSpec, TargetsPolicy
from mcp_pc_control.desktop import DesktopEntry, default_dirs, rank_apps
from mcp_pc_control.errors import PlanError, PolicyError
from mcp_pc_control.policy import PathPolicy
from mcp_pc_control.textutil import normalize_text

_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):")
_DESKTOP_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
# Opening these with xdg-open can run them instead of showing them.
_NEVER_OPEN_SUFFIXES = frozenset({".desktop", ".sh", ".run", ".appimage", ".bin", ".bat", ".exe"})
_LAUNCH_WAIT_SECONDS = 1.5


def _normalize_uri(uri: str) -> str:
    """Percent-encode spaces and the like ("spotify:search:bad bunny" works)."""
    return quote(uri, safe=":/?#[]@!$&'()*+,;=%~")


def _spawn(
    argv: list[str],
    popen: Callable[..., Any],
    wait: float = 0.0,
) -> int | None:
    """Start *argv* detached. Returns its exit code if it ended within *wait* seconds, else None."""
    proc = popen(
        argv,
        shell=False,
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if wait:
        try:
            return int(proc.wait(timeout=wait))
        except subprocess.TimeoutExpired:
            pass  # still running: it launched
    threading.Thread(target=proc.wait, daemon=True).start()  # reap it, no zombies
    return None


def _open_with_xdg(
    target: str, label: str, popen: Callable[..., Any], which: Callable[[str], str | None]
) -> dict[str, Any]:
    if which("xdg-open") is None:
        return {"ok": False, "status": "not_installed", "error": "No encuentro xdg-open."}
    _spawn(["xdg-open", target], popen)
    return {"ok": True, "status": "opened", "target": label}


def _launch_desktop(
    entry: DesktopEntry, popen: Callable[..., Any], which: Callable[[str], str | None]
) -> dict[str, Any]:
    if _DESKTOP_ID.match(entry.desktop_id) and which("gtk-launch"):
        argv = ["gtk-launch", entry.desktop_id]
    elif which("gio"):
        argv = ["gio", "launch", str(entry.path)]
    else:
        return {
            "ok": False,
            "status": "not_installed",
            "error": "No encuentro gtk-launch ni gio para abrir aplicaciones.",
        }
    code = _spawn(argv, popen, wait=_LAUNCH_WAIT_SECONDS)
    if code not in (None, 0):
        return {
            "ok": False,
            "status": "failed",
            "app": entry.name,
            "error": f"No pude abrir {entry.name}.",
        }
    return {"ok": True, "status": "launched", "app": entry.name}


def open_target(
    target: str,
    *,
    apps: dict[str, AppSpec],
    targets: TargetsPolicy,
    policy: PathPolicy,
    confirmed: bool = False,
    desktop_dirs: list[Path] | None = None,
    popen: Callable[..., Any] = subprocess.Popen,
    run: Callable[..., Any] = subprocess.run,
    which: Callable[[str], str | None] = shutil.which,
) -> dict[str, Any]:
    """Resolve *target* (URI, path, configured alias or installed app) and open it."""
    text = (target or "").strip()
    if not text:
        raise PlanError("Dime qué abrir.")
    if any(ord(ch) < 32 for ch in text):
        raise PolicyError("El destino contiene caracteres no válidos.")

    # 1) URI: only the schemes allowed in pc-control.json
    match = _SCHEME.match(text)
    if match and not text.startswith(("/", "~")):
        scheme = match.group(1).lower()
        if scheme not in targets.uri_schemes:
            allowed = ", ".join(targets.uri_schemes) or "ninguno"
            raise PolicyError(f"No abro enlaces '{scheme}:'. Esquemas permitidos: {allowed}.")
        uri = _normalize_uri(text)
        return _open_with_xdg(uri, uri, popen, which)

    # 2) a file or folder: opened with its default app
    if text.startswith(("~", "/")):
        path = policy.check(text)
        if not path.exists():
            raise PlanError(f"No existe: {text}")
        if path.is_file() and (
            path.suffix.lower() in _NEVER_OPEN_SUFFIXES or os.access(path, os.X_OK)
        ):
            raise PolicyError(
                "No abro programas ni scripts directamente; solo documentos y carpetas."
            )
        return _open_with_xdg(str(path), policy.display(path), popen, which)

    # 3) an alias from pc-control.json ("editor" -> ghostty -e nvim)
    wanted = normalize_text(text)
    if wanted in {normalize_text(key) for key in apps}:
        return open_alias(apps, text, confirmed, popen=popen, run=run, which=which)

    # 4) any installed app, by the name in its .desktop file, or an executable in PATH
    if targets.desktop_apps:
        dirs = desktop_dirs if desktop_dirs is not None else default_dirs(policy.home)
        ranked = rank_apps(text, dirs, which)
        if ranked:
            top = ranked[0][1]
            tied = [entry for entry, score in ranked if score == top]
            if len(tied) > 1:
                return {
                    "ok": True,
                    "status": "ambiguous",
                    "options": [entry.name for entry in tied[:5]],
                    "message": "Hay varias apps con ese nombre; pregunta al usuario cuál quiere.",
                }
            return _launch_desktop(tied[0], popen, which)

        if _DESKTOP_ID.match(text):
            exe = which(text) or which(text.lower())
            if exe is None and which is shutil.which:
                local_candidate = policy.home / ".local" / "bin" / text.lower()
                if local_candidate.is_file() and os.access(local_candidate, os.X_OK):
                    exe = str(local_candidate)
            if exe is not None:
                code = _spawn([exe], popen, wait=_LAUNCH_WAIT_SECONDS)
                if code not in (None, 0):
                    return {
                        "ok": False,
                        "status": "failed",
                        "app": text,
                        "error": f"No pude abrir {text}.",
                    }
                return {"ok": True, "status": "launched", "app": text}

        return {
            "ok": False,
            "status": "not_found",
            "error": f"No encuentro ninguna app llamada '{text}'.",
        }

    available = ", ".join(sorted(apps)) or "ninguna"
    raise PolicyError(f"No tengo configurada la app '{text}'. Apps disponibles: {available}.")
