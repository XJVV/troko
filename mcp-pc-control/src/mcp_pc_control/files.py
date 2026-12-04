"""Read-only exploration tools: list a folder/tree, find files by name, read text/Markdown files."""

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
MAX_TREE_DEPTH = 4
MAX_READ_CHARS = 20_000
DEFAULT_READ_CHARS = 6_000
SEARCH_SECONDS = 5.0
MAX_SCANNED = 200_000
# Heavy trees nobody searches by name.
_SKIP_DIRS = frozenset({"node_modules", "__pycache__", "site-packages"})
_BINARY_EXTENSIONS = frozenset(
    {
        "pdf",
        "png",
        "jpg",
        "jpeg",
        "gif",
        "webp",
        "bmp",
        "ico",
        "tif",
        "tiff",
        "heic",
        "avif",
        "zip",
        "tar",
        "gz",
        "tgz",
        "bz2",
        "xz",
        "7z",
        "rar",
        "zst",
        "mp3",
        "flac",
        "wav",
        "ogg",
        "m4a",
        "opus",
        "aac",
        "mp4",
        "mkv",
        "webm",
        "mov",
        "avi",
        "m4v",
        "iso",
        "rpm",
        "deb",
        "appimage",
        "exe",
        "msi",
        "dmg",
        "apk",
        "bin",
        "so",
        "dll",
        "onnx",
        "pyc",
        "pyo",
        "sqlite",
        "db",
        "woff",
        "woff2",
        "ttf",
        "otf",
    }
)


def _entry(
    policy: PathPolicy,
    path: Path,
    *,
    is_dir: bool,
    stat: os.stat_result,
    relative_path: str | None = None,
    entry_depth: int | None = None,
) -> dict[str, Any]:
    info: dict[str, Any] = {
        "name": path.name,
        "path": policy.display(path),
        "kind": "folder" if is_dir else "file",
        "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d"),
    }
    if not is_dir:
        info["size_bytes"] = stat.st_size
    if relative_path is not None:
        info["relative_path"] = relative_path
    if entry_depth is not None:
        info["depth"] = entry_depth
    return info


def _scan_dir_level(
    policy: PathPolicy,
    folder: Path,
    root: Path,
    current_depth: int,
    max_depth: int,
    entries: list[dict[str, Any]],
) -> None:
    try:
        with os.scandir(folder) as it:
            items = list(it)
    except OSError:
        return

    level_entries: list[tuple[bool, str, Path, os.stat_result]] = []
    for entry in items:
        if entry.name.startswith("."):
            continue
        child = folder / entry.name
        if policy.is_blocked(child):
            continue
        try:
            is_dir = entry.is_dir(follow_symlinks=False)
            stat = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        level_entries.append((is_dir, entry.name, child, stat))

    level_entries.sort(key=lambda item: (not item[0], item[1].casefold()))
    for is_dir, name, child, stat in level_entries:
        rel = str(child.relative_to(root))
        entries.append(
            _entry(
                policy,
                child,
                is_dir=is_dir,
                stat=stat,
                relative_path=rel if max_depth > 1 else None,
                entry_depth=current_depth if max_depth > 1 else None,
            )
        )
        if is_dir and current_depth < max_depth and name not in _SKIP_DIRS:
            _scan_dir_level(policy, child, root, current_depth + 1, max_depth, entries)


def list_dir(
    policy: PathPolicy,
    raw_path: str = "~",
    limit: int = LIST_LIMIT,
    depth: int = 1,
) -> dict[str, Any]:
    """List visible entries of a folder (or bounded tree when depth > 1)."""
    path = policy.check(raw_path)
    if not path.is_dir():
        raise PlanError(f"No es una carpeta (o no existe): {raw_path}")

    clamped_depth = max(1, min(int(depth), MAX_TREE_DEPTH))
    clamped_limit = max(1, min(int(limit), LIST_LIMIT))
    entries: list[dict[str, Any]] = []
    _scan_dir_level(policy, path, path, 1, clamped_depth, entries)

    return {
        "ok": True,
        "path": policy.display(path),
        "depth": clamped_depth,
        "count": len(entries),
        "truncated": len(entries) > clamped_limit,
        "entries": entries[:clamped_limit],
    }


def read_text_file(
    policy: PathPolicy,
    raw_path: str,
    max_chars: int = DEFAULT_READ_CHARS,
    offset: int = 0,
) -> dict[str, Any]:
    """Read a plain-text or Markdown file safely within allowed_roots."""
    expanded = policy.expand(raw_path)
    if os.path.islink(expanded):
        raise PlanError(f"Es un enlace simbólico; no lo leo por seguridad: {raw_path}")
    path = policy.check(raw_path)
    if not path.exists():
        raise PlanError(f"No existe el archivo: {raw_path}")
    if not path.is_file():
        raise PlanError(f"No es un archivo regular: {raw_path}")

    ext = path.suffix.lstrip(".").lower()
    if ext in _BINARY_EXTENSIONS:
        raise PlanError(
            f"'{path.name}' es un archivo binario (.{ext}), no texto plano ni Markdown."
        )

    clamped_chars = max(200, min(int(max_chars), MAX_READ_CHARS))
    clamped_offset = max(0, min(int(offset), 500_000))

    try:
        with open(path, "rb") as fh:
            probe = fh.read(4096)
            if b"\x00" in probe:
                raise PlanError(f"'{path.name}' contiene datos binarios y no es texto legible.")
            fh.seek(0)
            raw_bytes = fh.read(MAX_READ_CHARS * 4 + clamped_offset * 4 + 4096)
            # Check total file size to know if the file itself exceeded our read cap.
            fh.seek(0, os.SEEK_END)
            total_bytes = fh.tell()
    except OSError as exc:
        raise PlanError(f"No pude leer '{path.name}': {exc}") from exc

    text = raw_bytes.decode("utf-8", errors="replace")
    total_chars = len(text)
    if clamped_offset >= total_chars and total_chars > 0:
        return {
            "ok": True,
            "path": policy.display(path),
            "content": "",
            "offset": clamped_offset,
            "returned_chars": 0,
            "total_chars": total_chars,
            "truncated": False,
            "next_offset": None,
        }

    end = clamped_offset + clamped_chars
    chunk = text[clamped_offset:end]
    truncated = end < total_chars or len(raw_bytes) < total_bytes
    next_offset = end if truncated else None

    return {
        "ok": True,
        "path": policy.display(path),
        "content": chunk,
        "offset": clamped_offset,
        "returned_chars": len(chunk),
        "total_chars": total_chars,
        "truncated": truncated,
        "next_offset": next_offset,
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
