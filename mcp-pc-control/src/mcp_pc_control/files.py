"""Read-only exploration tools: list a folder, find files by name."""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from mcp_pc_control.errors import PlanError
from mcp_pc_control.policy import PathPolicy
from mcp_pc_control.textutil import normalize_text

LIST_LIMIT = 200
MAX_DEPTH = 8
MAX_SCANNED = 200_000
SEARCH_SECONDS = 5.0
# Heavy trees nobody searches by name.
_SKIP_DIRS = frozenset({"node_modules", "__pycache__", "site-packages"})


def _entry(policy: PathPolicy, path: Path, *, is_dir: bool, stat: os.stat_result) -> dict[str, Any]:
    info: dict[str, Any] = {
        "name": path.name,
        "path": policy.display(path),
        "kind": "folder" if is_dir else "file",
        "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d"),
    }
    if not is_dir:
        info["size_bytes"] = stat.st_size
    return info


def list_dir(policy: PathPolicy, raw_path: str = "~", limit: int = LIST_LIMIT) -> dict[str, Any]:
    """List the visible entries of a folder (folders first). Names only, never contents."""
    path = policy.check(raw_path)
    if not path.is_dir():
        raise PlanError(f"No es una carpeta (o no existe): {raw_path}")

    entries: list[dict[str, Any]] = []
    with os.scandir(path) as it:
        for entry in it:
            if entry.name.startswith("."):
                continue
            child = path / entry.name
            if policy.is_blocked(child):
                continue
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                stat = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            entries.append(_entry(policy, child, is_dir=is_dir, stat=stat))

    entries.sort(key=lambda e: (e["kind"] != "folder", e["name"].casefold()))
    return {
        "ok": True,
        "path": policy.display(path),
        "count": len(entries),
        "truncated": len(entries) > limit,
        "entries": entries[:limit],
    }


def find_files(
    policy: PathPolicy,
    query: str,
    raw_root: str = "~",
    max_results: int = 20,
    *,
    clock: Callable[[], float] = time.monotonic,
    max_depth: int = MAX_DEPTH,
    max_scanned: int = MAX_SCANNED,
    seconds: float = SEARCH_SECONDS,
) -> dict[str, Any]:
    """Find files and folders whose name contains every word of *query*."""
    tokens = normalize_text(query).split()
    if not tokens:
        raise PlanError("Dime qué nombre buscar.")
    root = policy.check(raw_root)
    if not root.is_dir():
        raise PlanError(f"No es una carpeta (o no existe): {raw_root}")
    max_results = max(1, min(int(max_results), 100))

    results: list[dict[str, Any]] = []
    reason: str | None = None
    scanned = 0
    deadline = clock() + seconds

    def matches(name: str) -> bool:
        folded = normalize_text(name)
        return all(token in folded for token in tokens)

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        here = Path(dirpath)
        depth = len(here.relative_to(root).parts)
        # prune: hidden, heavy, blocked folders and anything too deep
        dirnames[:] = sorted(
            d
            for d in dirnames
            if not d.startswith(".")
            and d not in _SKIP_DIRS
            and not policy.is_blocked(here / d)
            and depth < max_depth
        )
        names = [(d, True) for d in dirnames] + [(f, False) for f in sorted(filenames)]
        for name, is_dir in names:
            scanned += 1
            if name.startswith(".") or not matches(name):
                continue
            child = here / name
            if os.path.islink(child) or policy.is_blocked(child):
                continue
            try:
                stat = child.stat()
            except OSError:
                continue
            results.append(_entry(policy, child, is_dir=is_dir, stat=stat))
            if len(results) >= max_results:
                reason = "max_results"
                break
        if reason:
            break
        if scanned >= max_scanned:
            reason = "scan_limit"
            break
        if clock() > deadline:
            reason = "timeout"
            break

    return {
        "ok": True,
        "query": query,
        "root": policy.display(root),
        "count": len(results),
        "truncated": reason is not None,
        "stopped_because": reason,
        "results": results,
    }
