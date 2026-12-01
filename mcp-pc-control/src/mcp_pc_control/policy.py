"""Path permission checks: what may be listed, searched, moved."""

from __future__ import annotations

import os
from fnmatch import fnmatchcase
from pathlib import Path

from mcp_pc_control.config import BUILTIN_BLOCKED_PATHS, PathsPolicy
from mcp_pc_control.errors import PolicyError


def is_within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


class PathPolicy:
    """Resolves user-supplied paths and enforces roots and the block list.

    Every check works on the *real* path (symlinks resolved), so a link inside an
    allowed folder cannot lead into a blocked one.
    """

    def __init__(self, paths: PathsPolicy, home: Path) -> None:
        self.home = Path(os.path.realpath(home))
        self.allowed_roots = [self._real(r) for r in paths.allowed_roots]
        self.organize_roots = [self._real(r) for r in paths.organize_roots]
        self._blocked_prefixes: list[Path] = []
        self._blocked_globs: list[list[str]] = []
        for pattern in (*BUILTIN_BLOCKED_PATHS, *paths.blocked_paths):
            if pattern.startswith("**/"):
                self._blocked_globs.append(pattern[3:].strip("/").split("/"))
            else:
                self._blocked_prefixes.append(self._real(pattern))

    # ── resolving ───────────────────────────────────────────────────────

    def _expand(self, raw: str) -> Path:
        text = raw.strip()
        if not text:
            raise PolicyError("La ruta está vacía.")
        if text == "~":
            path = self.home
        elif text.startswith("~/"):
            path = self.home / text[2:]
        elif text.startswith("~"):
            raise PolicyError("Solo se admite ~ para la carpeta personal del usuario.")
        else:
            path = Path(text)
            if not path.is_absolute():
                path = self.home / path
        return Path(os.path.normpath(path))

    def _real(self, raw: str) -> Path:
        return Path(os.path.realpath(self._expand(raw)))

    def display(self, path: Path) -> str:
        """Show *path* relative to the home folder (``~/Descargas``), friendlier to read."""
        if is_within(path, self.home):
            relative = path.relative_to(self.home)
            return "~" if str(relative) == "." else f"~/{relative}"
        return str(path)

    # ── checks ──────────────────────────────────────────────────────────

    def is_blocked(self, path: Path) -> bool:
        if any(is_within(path, prefix) for prefix in self._blocked_prefixes):
            return True
        parts = path.parts
        for pattern in self._blocked_globs:
            size = len(pattern)
            for i in range(len(parts) - size + 1):
                if all(fnmatchcase(parts[i + j], pattern[j]) for j in range(size)):
                    return True
        return False

    def check(self, raw: str, *, roots: list[Path] | None = None) -> Path:
        """Return the real path for *raw* or raise ``PolicyError`` if it is not allowed."""
        path = self._real(raw)
        allowed = self.allowed_roots if roots is None else roots
        if not any(is_within(path, root) for root in allowed):
            raise PolicyError(f"Esa ruta está fuera de las carpetas permitidas: {raw}")
        if self.is_blocked(path):
            raise PolicyError(f"Esa ruta está bloqueada por la política de seguridad: {raw}")
        return path
