"""Filesystem helpers shared by organize and the file actions."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from mcp_pc_control.errors import PlanError


def safe_component(name: str) -> bool:
    """A single, visible path component (no separators, no ``.`` / ``..``, not hidden)."""
    return name not in ("", ".", "..") and "/" not in name and not name.startswith(".")


def unique_path(dst: Path, taken: set[Path]) -> Path:
    """First free variant of *dst*: ``a.pdf``, ``a (1).pdf``, ``a (2).pdf``..."""
    candidate, n = dst, 0
    while os.path.lexists(candidate) or candidate in taken:
        n += 1
        candidate = dst.with_name(f"{dst.stem} ({n}){dst.suffix}")
    return candidate


def move_no_clobber(src: Path, dst: Path) -> None:
    """Move the file *src* to *dst* without ever overwriting an existing file."""
    try:
        os.link(src, dst)  # raises FileExistsError if dst exists
    except FileExistsError:
        raise
    except OSError:
        # Filesystem without hard links: best-effort check, then rename.
        if os.path.lexists(dst):
            raise FileExistsError(str(dst)) from None
        os.rename(src, dst)
        return
    try:
        os.unlink(src)
    except OSError:
        os.unlink(dst)  # never leave the file under two names
        raise


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PlanError("El archivo del plan está dañado.") from exc
    if not isinstance(data, dict):
        raise PlanError("El archivo del plan está dañado.")
    return data
