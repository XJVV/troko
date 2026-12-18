"""Move a file or send it to the trash, with a history so the last action can be undone.

Rules (all enforced here, not left to the model):
* only inside ``write_roots``; never through symlinks; never the roots themselves or the
  first-level folders of a root (``~/Documentos``, ``~/Proyectos``...);
* nothing is ever overwritten;
* "delete" means the XDG trash (what the file manager shows), never ``rm``;
* every action is recorded, and the history file is re-validated before an undo.
"""

from __future__ import annotations

import errno
import os
import re
import secrets
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

from mcp_pc_control.errors import PlanError, PolicyError
from mcp_pc_control.fsutil import move_no_clobber, read_json, write_json
from mcp_pc_control.policy import PathPolicy, is_within

_ACTION_ID = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{6}$")
_PROTECTED = (
    "Por seguridad no muevo ni borro raíces ni carpetas de primer nivel "
    "(por ejemplo ~/Documentos); hazlo desde el explorador de archivos."
)
_SRC_ALIASES = ("src", "source", "source_path")
_DST_ALIASES = ("dst", "destination", "destination_path")


def normalize_move_arguments(arguments: dict[str, Any]) -> dict[str, str]:
    """Centralized adapter mapping legacy move_file arg names to canonical (src, dst)."""
    if not isinstance(arguments, dict):
        raise PlanError("Los argumentos de move_file deben ser un objeto JSON.")
    allowed = set(_SRC_ALIASES) | set(_DST_ALIASES)
    unknown = sorted(k for k in arguments if k not in allowed)
    if unknown:
        raise PlanError(
            f"Argumentos no reconocidos para move_file: {', '.join(unknown)}. Usa 'src' y 'dst'."
        )

    def _pick(aliases: tuple[str, ...], canonical: str) -> str:
        found: list[tuple[str, str]] = []
        for key in aliases:
            if key in arguments and arguments[key] is not None:
                val = arguments[key]
                if not isinstance(val, str) or not val.strip():
                    raise PlanError(f"El argumento '{key}' debe ser una ruta de texto no vacía.")
                found.append((key, val.strip()))
        if not found:
            raise PlanError(f"Falta el argumento requerido '{canonical}' para move_file.")
        distinct = {val for _, val in found}
        if len(distinct) > 1:
            names = ", ".join(k for k, _ in found)
            raise PlanError(f"Argumentos contradictorios para '{canonical}': {names}.")
        return found[0][1]

    return {
        "src": _pick(_SRC_ALIASES, "src"),
        "dst": _pick(_DST_ALIASES, "dst"),
    }


class FileActions:
    def __init__(
        self,
        policy: PathPolicy,
        history_dir: Path,
        trash_dir: Path,
        *,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.policy = policy
        self.history_dir = Path(history_dir) / "files"
        self.trash_dir = Path(trash_dir)
        self._now = now

    # ── helpers ─────────────────────────────────────────────────────────

    def _new_id(self) -> str:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(self._now()))
        return f"{stamp}-{secrets.token_hex(3)}"

    def _record_path(self, action_id: str) -> Path:
        action_id = (action_id or "").strip()
        if not _ACTION_ID.match(action_id):
            raise PlanError("Identificador de acción no válido.")
        return self.history_dir / f"{action_id}.json"

    def _source(self, raw: str) -> Path:
        """A real, unprotected file or folder inside the write roots."""
        if os.path.islink(self.policy.expand(raw)):
            raise PlanError("Es un enlace simbólico; no lo muevo ni lo borro.")
        path = self.policy.check_write(raw)
        if not os.path.lexists(path):
            raise PlanError(f"No existe: {raw}")
        if self.policy.is_protected(path):
            raise PolicyError(_PROTECTED)
        return path

    def _ensure_parent(self, parent: Path) -> list[str]:
        """Create missing parent folders (inside the write roots). Returns the new ones."""
        if parent.is_dir():
            return []
        if os.path.lexists(parent):
            raise PlanError("El destino no es una carpeta.")
        self.policy.check_write(str(parent))
        missing: list[Path] = []
        cursor = parent
        while not os.path.lexists(cursor):
            missing.append(cursor)
            cursor = cursor.parent
        created: list[str] = []
        for directory in reversed(missing):
            os.mkdir(directory)
            created.append(str(directory))
        return created

    @staticmethod
    def _rmdir_quietly(directories: list[str]) -> None:
        for directory in reversed(directories):
            try:
                if not os.path.islink(directory):
                    os.rmdir(directory)  # only if empty
            except OSError:
                pass

    @staticmethod
    def _relocate(src: Path, dst: Path) -> None:
        """Atomic, no-overwrite move of a file or a folder within one filesystem."""
        try:
            if src.is_dir():
                if os.path.lexists(dst):
                    raise FileExistsError(str(dst))
                os.rename(src, dst)
            else:
                move_no_clobber(src, dst)
        except FileExistsError as exc:
            raise PlanError(f"Ya existe algo llamado '{dst.name}' en ese destino.") from exc
        except OSError as exc:
            if exc.errno == errno.EXDEV:
                raise PlanError("Mover entre discos distintos todavía no está soportado.") from exc
            raise PlanError(f"No pude hacerlo ({type(exc).__name__}).") from exc

    def _save(self, action_id: str, record: dict[str, Any]) -> None:
        write_json(
            self._record_path(action_id),
            {"action_id": action_id, "at": self._now(), "undone_at": None, **record},
        )

    # ── mkdir ───────────────────────────────────────────────────────────

    def create_directory(self, raw: str) -> dict[str, Any]:
        """Create a directory (and missing parents) inside write_roots."""
        expanded = self.policy.expand(raw)
        if os.path.islink(expanded):
            raise PlanError("Es un enlace simbólico; no puedo crear una carpeta ahí.")
        target = self.policy.check_write(raw)
        if os.path.lexists(target) and not target.is_dir():
            raise PlanError(f"Ya existe un archivo con ese nombre: {self.policy.display(target)}")
        created = self._ensure_parent(target)
        return {
            "path": self.policy.display(target),
            "created": bool(created),
            "created_dirs": [self.policy.display(Path(p)) for p in created],
        }

    # ── move ────────────────────────────────────────────────────────────

    def move_from_payload(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Validate & normalize move_file arguments through the canonical adapter."""
        canonical = normalize_move_arguments(arguments)
        return self.move(canonical["src"], canonical["dst"])

    def move(self, src_raw: str, dst_raw: str) -> dict[str, Any]:
        """Move a file/folder to a new place or name. *dst_raw* may be an existing folder."""
        src = self._source(src_raw)
        into_folder = dst_raw.strip().endswith("/")  # "Facturas/" always means a folder
        dst = Path(os.path.realpath(self.policy.expand(dst_raw)))
        if into_folder or dst.is_dir():
            final = dst / src.name
        else:
            if not os.path.lexists(dst) and src.suffix and not dst.suffix:
                raise PlanError(
                    f"'{dst.name}' no existe y no tiene extensión: si es una carpeta nueva, "
                    f"termina el destino en '/' (por ejemplo '{dst.name}/'); si quieres "
                    "renombrar el archivo, incluye la extensión."
                )
            final = dst
        final = self.policy.check_write(str(final))

        if final == src:
            raise PlanError("Ya está ahí.")
        if src.is_dir() and is_within(final, src):
            raise PlanError("No puedo mover una carpeta dentro de sí misma.")
        if os.path.lexists(final):
            raise PlanError(
                f"Ya existe algo llamado '{final.name}' en el destino; elige otro nombre o carpeta."
            )

        created = self._ensure_parent(final.parent)
        try:
            self._relocate(src, final)
        except PlanError:
            self._rmdir_quietly(created)
            raise

        action_id = self._new_id()
        self._save(
            action_id,
            {"kind": "move", "src": str(src), "dst": str(final), "created_dirs": created},
        )
        return {
            "ok": True,
            "action_id": action_id,
            "moved": f"{self.policy.display(src)} → {self.policy.display(final)}",
            "can_undo": True,
        }

    # ── trash ───────────────────────────────────────────────────────────

    def _trash_name(self, files_dir: Path, info_dir: Path, base: str) -> str:
        stem, suffix = os.path.splitext(base)
        name, n = base, 1
        while os.path.lexists(files_dir / name) or os.path.lexists(info_dir / f"{name}.trashinfo"):
            n += 1
            name = f"{stem}.{n}{suffix}"
        return name

    def trash(self, path_raw: str) -> dict[str, Any]:
        """Send a file/folder to the trash (recoverable from the file manager or undo)."""
        path = self._source(path_raw)
        files_dir, info_dir = self.trash_dir / "files", self.trash_dir / "info"
        files_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        info_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

        name = self._trash_name(files_dir, info_dir, path.name)
        info_path = info_dir / f"{name}.trashinfo"
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(self._now()))
        with open(info_path, "x", encoding="utf-8") as handle:  # exclusive: never overwrite
            handle.write(
                f"[Trash Info]\nPath={quote(str(path), safe='/')}\nDeletionDate={stamp}\n"
            )
        try:
            self._relocate(path, files_dir / name)
        except PlanError:
            info_path.unlink(missing_ok=True)
            raise

        action_id = self._new_id()
        self._save(action_id, {"kind": "trash", "original": str(path), "trashed_name": name})
        return {
            "ok": True,
            "action_id": action_id,
            "trashed": self.policy.display(path),
            "can_undo": True,
        }

    # ── undo ────────────────────────────────────────────────────────────

    def _latest(self) -> Path:
        best: tuple[float, Path] | None = None
        paths = self.history_dir.glob("*.json") if self.history_dir.is_dir() else []
        for path in paths:
            try:
                data = read_json(path)
            except PlanError:
                continue
            if data.get("undone_at") is None:
                at = float(data.get("at", 0))
                if best is None or at > best[0]:
                    best = (at, path)
        if best is None:
            raise PlanError("No hay ninguna acción de archivos que deshacer.")
        return best[1]

    def undo(self, action_id: str | None = None) -> dict[str, Any]:
        """Revert the last move/trash (or the given one)."""
        if action_id:
            path = self._record_path(action_id)
            if not path.is_file():
                raise PlanError("No hay historial de esa acción.")
        else:
            path = self._latest()
        data = read_json(path)
        if data.get("undone_at") is not None:
            raise PlanError("Esa acción ya se deshizo.")

        kind = data.get("kind")
        if kind == "move":
            summary = self._undo_move(data)
        elif kind == "trash":
            summary = self._undo_trash(data)
        else:
            raise PlanError("La acción del historial no es válida.")

        data["undone_at"] = self._now()
        write_json(path, data)
        return {"ok": True, "action_id": data["action_id"], "kind": kind, **summary}

    def _undo_move(self, data: dict[str, Any]) -> dict[str, Any]:
        try:
            src = self.policy.check_write(str(data["src"]))
            dst = self.policy.check_write(str(data["dst"]))
            created = [str(d) for d in data.get("created_dirs", [])]
        except (KeyError, TypeError) as exc:
            raise PlanError("La acción del historial no es válida.") from exc
        for directory in created:
            self.policy.check_write(directory)
        if str(src) != str(data["src"]) or str(dst) != str(data["dst"]):
            raise PlanError("La acción del historial no es válida (cambió una ruta).")
        if not os.path.lexists(dst) or os.path.islink(dst):
            raise PlanError("Ya no está en su nueva ubicación; no puedo deshacerlo.")
        if os.path.lexists(src):
            raise PlanError("Ya hay algo en la ubicación original; no lo piso.")

        recreated = self._ensure_parent(src.parent)
        try:
            self._relocate(dst, src)
        except PlanError:
            self._rmdir_quietly(recreated)
            raise
        self._rmdir_quietly(created)
        return {"restored": self.policy.display(src)}

    def _undo_trash(self, data: dict[str, Any]) -> dict[str, Any]:
        try:
            original = self.policy.check_write(str(data["original"]))
            name = str(data["trashed_name"])
        except (KeyError, TypeError) as exc:
            raise PlanError("La acción del historial no es válida.") from exc
        unsafe_name = name in ("", ".", "..") or name != os.path.basename(name)
        if str(original) != str(data["original"]) or unsafe_name:
            raise PlanError("La acción del historial no es válida.")

        trashed = self.trash_dir / "files" / name
        if not os.path.lexists(trashed):
            raise PlanError("Ya no está en la papelera (¿la vaciaste?).")
        if os.path.lexists(original):
            raise PlanError("Ya hay algo en la ubicación original; no lo piso.")

        recreated = self._ensure_parent(original.parent)
        try:
            self._relocate(trashed, original)
        except PlanError:
            self._rmdir_quietly(recreated)
            raise
        (self.trash_dir / "info" / f"{name}.trashinfo").unlink(missing_ok=True)
        return {"restored": self.policy.display(original)}
