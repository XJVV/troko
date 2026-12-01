"""Organize a folder safely: propose a plan, apply it on confirmation, undo it later.

Safety rules:
* Only the top-level regular files of a folder inside ``organize_roots`` are moved
  (no recursion, no folders, no symlinks, no hidden files, no half-downloaded files).
* A file is never overwritten: a name clash gets a " (1)" suffix.
* The plan JSON on disk is re-validated before use (it is never trusted blindly).
* Every applied plan leaves a history file, so ``undo`` can put files back.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mcp_pc_control.errors import PlanError, PolicyError
from mcp_pc_control.policy import PathPolicy

MAX_MOVES = 500
MIN_AGE_SECONDS = 60  # newer files may still be downloading
PLAN_TTL_SECONDS = 24 * 3600
_PLAN_ID = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{6}$")
_PARTIAL_EXTENSIONS = frozenset({"part", "crdownload", "tmp", "download", "opdownload"})

OTHER = "Otros"
CATEGORY_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "Imágenes": ("jpg", "jpeg", "png", "gif", "webp", "svg", "bmp", "heic", "avif", "tif", "tiff"),
    "PDF": ("pdf",),
    "Documentos": ("doc", "docx", "odt", "txt", "rtf", "md", "epub", "pages"),
    "Hojas de cálculo": ("xls", "xlsx", "ods", "csv"),
    "Presentaciones": ("ppt", "pptx", "odp", "key"),
    "Audio": ("mp3", "flac", "wav", "ogg", "m4a", "opus", "aac"),
    "Video": ("mp4", "mkv", "webm", "mov", "avi", "m4v"),
    "Comprimidos": ("zip", "tar", "gz", "tgz", "bz2", "xz", "7z", "rar", "zst"),
    "Código": (
        "py", "js", "ts", "html", "css", "sh", "ipynb", "c", "cpp", "h", "java", "rs", "go",
        "json", "yaml", "yml", "toml",
    ),  # fmt: skip
    "Instaladores": ("rpm", "deb", "appimage", "flatpakref", "iso", "exe", "msi", "dmg", "apk"),
}
_EXT_TO_CATEGORY = {ext: cat for cat, exts in CATEGORY_EXTENSIONS.items() for ext in exts}


def category_for(name: str) -> str:
    ext = os.path.splitext(name)[1].lstrip(".").lower()
    return _EXT_TO_CATEGORY.get(ext, OTHER)


def _safe_component(name: str) -> bool:
    return name not in ("", ".", "..") and "/" not in name and not name.startswith(".")


def _unique(dst: Path, taken: set[Path]) -> Path:
    """First free variant of *dst*: ``a.pdf``, ``a (1).pdf``, ``a (2).pdf``..."""
    candidate, n = dst, 0
    while os.path.lexists(candidate) or candidate in taken:
        n += 1
        candidate = dst.with_name(f"{dst.stem} ({n}){dst.suffix}")
    return candidate


def _move_no_clobber(src: Path, dst: Path) -> None:
    """Move *src* to *dst* without ever overwriting an existing file."""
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


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PlanError("El archivo del plan está dañado.") from exc
    if not isinstance(data, dict):
        raise PlanError("El archivo del plan está dañado.")
    return data


class Organizer:
    def __init__(
        self,
        policy: PathPolicy,
        staging_dir: Path,
        history_dir: Path,
        *,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.policy = policy
        self.staging_dir = Path(staging_dir)
        self.history_dir = Path(history_dir)
        self._now = now

    # ── paths of the state files ────────────────────────────────────────

    @staticmethod
    def _check_id(plan_id: str) -> str:
        plan_id = (plan_id or "").strip()
        if not _PLAN_ID.match(plan_id):
            raise PlanError("Identificador de plan no válido.")
        return plan_id

    def _staged(self, plan_id: str) -> Path:
        return self.staging_dir / f"{self._check_id(plan_id)}.json"

    def _history(self, plan_id: str) -> Path:
        return self.history_dir / f"{self._check_id(plan_id)}.json"

    def _new_id(self) -> str:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(self._now()))
        return f"{stamp}-{secrets.token_hex(3)}"

    # ── propose ─────────────────────────────────────────────────────────

    def propose(self, raw_path: str, by: str = "category") -> dict[str, Any]:
        """Build a plan for the files in a folder. Moves NOTHING."""
        if by not in ("category", "date"):
            raise PlanError("El criterio 'by' debe ser 'category' o 'date'.")
        if not self.policy.organize_roots:
            raise PolicyError(
                "No hay carpetas configuradas para organizar (organize_roots en pc-control.json)."
            )
        root = self.policy.check(raw_path, roots=self.policy.organize_roots)
        if not root.is_dir():
            raise PlanError(f"No es una carpeta (o no existe): {raw_path}")

        now = self._now()
        skipped: dict[str, int] = {}

        def skip(reason: str) -> None:
            skipped[reason] = skipped.get(reason, 0) + 1

        with os.scandir(root) as it:
            entries = sorted(it, key=lambda e: e.name.casefold())

        candidates: list[tuple[str, float]] = []
        for entry in entries:
            name = entry.name
            if name.startswith("."):
                skip("ocultos")
            elif entry.is_symlink():
                skip("enlaces simbólicos")
            elif not entry.is_file(follow_symlinks=False):
                skip("carpetas")
            elif self.policy.is_blocked(root / name):
                skip("bloqueados por la política")
            elif os.path.splitext(name)[1].lstrip(".").lower() in _PARTIAL_EXTENSIONS:
                skip("descargas incompletas")
            else:
                mtime = entry.stat(follow_symlinks=False).st_mtime
                if now - mtime < MIN_AGE_SECONDS:
                    skip("recientes (menos de 1 minuto)")
                else:
                    candidates.append((name, mtime))

        moves: list[dict[str, str]] = []
        taken: set[Path] = set()
        truncated = False
        for name, mtime in candidates:
            if len(moves) >= MAX_MOVES:
                truncated = True
                break
            folder = category_for(name) if by == "category" else time.strftime(
                "%Y-%m", time.localtime(mtime)
            )
            dest_dir = root / folder
            if os.path.islink(dest_dir) or (
                os.path.lexists(dest_dir) and not os.path.isdir(dest_dir)
            ):
                skip(f"choca con algo llamado '{folder}'")
                continue
            dst = _unique(dest_dir / name, taken)
            taken.add(dst)
            moves.append({"src": str(root / name), "dst": str(dst), "folder": folder})

        if not moves:
            return {
                "ok": True,
                "plan_id": None,
                "total_moves": 0,
                "folder": self.policy.display(root),
                "skipped": skipped,
                "message": "No hay nada que organizar en esa carpeta.",
            }

        plan_id = self._new_id()
        _write_json(
            self._staged(plan_id),
            {
                "plan_id": plan_id,
                "created_at": now,
                "root": str(root),
                "by": by,
                "moves": moves,
            },
        )

        per_folder: dict[str, int] = {}
        for move in moves:
            per_folder[move["folder"]] = per_folder.get(move["folder"], 0) + 1
        return {
            "ok": True,
            "plan_id": plan_id,
            "folder": self.policy.display(root),
            "by": by,
            "total_moves": len(moves),
            "per_folder": per_folder,
            "examples": [
                {"file": Path(m["src"]).name, "to": m["folder"]} for m in moves[:5]
            ],
            "skipped": skipped,
            "truncated": truncated,
            "expires_in_hours": PLAN_TTL_SECONDS // 3600,
            "note": (
                "NADA se ha movido todavía. Resume el plan al usuario en una o dos oraciones "
                "y pregunta si lo aplica; solo entonces llama a apply_organize."
            ),
        }

    # ── validation shared by apply and undo ─────────────────────────────

    def _validated(self, data: dict[str, Any]) -> tuple[Path, list[dict[str, str]]]:
        """Re-check a plan/history file against the policy; never trust the JSON on disk."""
        try:
            raw_root = str(data["root"])
            moves = list(data["moves"])
        except (KeyError, TypeError) as exc:
            raise PlanError("El plan no es válido.") from exc

        root = self.policy.check(raw_root, roots=self.policy.organize_roots)
        if str(root) != raw_root:
            raise PlanError("La carpeta del plan cambió desde que se creó. Genera uno nuevo.")

        clean: list[dict[str, str]] = []
        for move in moves:
            try:
                src, dst = Path(str(move["src"])), Path(str(move["dst"]))
            except (KeyError, TypeError) as exc:
                raise PlanError("El plan no es válido.") from exc
            ok = (
                src.parent == root
                and dst.parent.parent == root
                and _safe_component(src.name)
                and _safe_component(dst.name)
                and _safe_component(dst.parent.name)
                and not self.policy.is_blocked(src)
            )
            if not ok:
                raise PlanError("El plan no es válido (parece modificado). No se movió nada.")
            clean.append({"src": str(src), "dst": str(dst)})

        for created in data.get("created_dirs", []):
            path = Path(str(created))
            if not (path.parent == root and _safe_component(path.name)):
                raise PlanError("El plan no es válido (parece modificado).")
        return root, clean

    # ── apply ───────────────────────────────────────────────────────────

    def apply(self, plan_id: str) -> dict[str, Any]:
        """Execute a staged plan. Call only after the user confirmed it."""
        staged = self._staged(plan_id)
        if not staged.is_file():
            raise PlanError("No existe ese plan (¿ya se aplicó o se descartó?).")
        data = _read_json(staged)

        if self._now() - float(data.get("created_at", 0)) > PLAN_TTL_SECONDS:
            staged.unlink(missing_ok=True)
            raise PlanError("El plan caducó (más de 24 horas). Genera uno nuevo.")

        root, moves = self._validated(data)  # raises before anything is touched

        created_dirs: list[str] = []
        moved: list[dict[str, str]] = []
        skipped: list[dict[str, str]] = []
        try:
            for move in moves:
                src, dst = Path(move["src"]), Path(move["dst"])
                if os.path.islink(src) or not os.path.isfile(src):
                    skipped.append({"file": src.name, "reason": "ya no está ahí"})
                    continue
                dest_dir = dst.parent
                if os.path.islink(dest_dir) or (
                    os.path.lexists(dest_dir) and not os.path.isdir(dest_dir)
                ):
                    skipped.append({"file": src.name, "reason": "la carpeta destino no es válida"})
                    continue
                try:
                    if not os.path.isdir(dest_dir):
                        os.mkdir(dest_dir)
                        created_dirs.append(str(dest_dir))
                    final = _unique(dst, set())
                    _move_no_clobber(src, final)
                except OSError as exc:
                    skipped.append({"file": src.name, "reason": type(exc).__name__})
                    continue
                moved.append({"src": str(src), "dst": str(final)})
        finally:
            if moved:
                _write_json(
                    self._history(data["plan_id"]),
                    {
                        "plan_id": data["plan_id"],
                        "applied_at": self._now(),
                        "root": str(root),
                        "moves": moved,
                        "created_dirs": created_dirs,
                        "undone_at": None,
                    },
                )
            else:
                for directory in reversed(created_dirs):
                    try:
                        os.rmdir(directory)
                    except OSError:
                        pass

        staged.unlink(missing_ok=True)
        return {
            "ok": True,
            "plan_id": data["plan_id"],
            "moved": len(moved),
            "skipped": skipped,
            "can_undo": bool(moved),
            "note": "Se puede deshacer con undo_organize.",
        }

    # ── discard / undo ──────────────────────────────────────────────────

    def discard(self, plan_id: str) -> dict[str, Any]:
        staged = self._staged(plan_id)
        if not staged.is_file():
            raise PlanError("No existe ese plan (¿ya se aplicó o se descartó?).")
        staged.unlink()
        return {"ok": True, "discarded": True, "plan_id": plan_id}

    def _latest_applied(self) -> Path:
        best: tuple[float, Path] | None = None
        for path in self.history_dir.glob("*.json") if self.history_dir.is_dir() else []:
            try:
                data = _read_json(path)
            except PlanError:
                continue
            if data.get("undone_at") is None:
                applied = float(data.get("applied_at", 0))
                if best is None or applied > best[0]:
                    best = (applied, path)
        if best is None:
            raise PlanError("No hay ningún plan aplicado que deshacer.")
        return best[1]

    def undo(self, plan_id: str | None = None) -> dict[str, Any]:
        """Put the files of an applied plan back (the latest one if no id is given)."""
        if plan_id:
            path = self._history(plan_id)
            if not path.is_file():
                raise PlanError("No hay historial de ese plan.")
        else:
            path = self._latest_applied()
        data = _read_json(path)
        if data.get("undone_at") is not None:
            raise PlanError("Ese plan ya se deshizo.")

        root, moves = self._validated(data)
        restored = 0
        skipped: list[dict[str, str]] = []
        for move in reversed(moves):
            src, dst = Path(move["src"]), Path(move["dst"])
            if os.path.islink(dst) or not os.path.isfile(dst):
                skipped.append({"file": dst.name, "reason": "ya no está en su nueva ubicación"})
            elif os.path.lexists(src):
                skipped.append({"file": src.name, "reason": "ya hay un archivo con ese nombre"})
            else:
                try:
                    _move_no_clobber(dst, src)
                    restored += 1
                except OSError as exc:
                    skipped.append({"file": dst.name, "reason": type(exc).__name__})

        for created in reversed(data.get("created_dirs", [])):
            try:
                if not os.path.islink(created):
                    os.rmdir(created)  # only succeeds if now empty
            except OSError:
                pass

        data["undone_at"] = self._now()
        _write_json(path, data)
        return {
            "ok": True,
            "plan_id": data["plan_id"],
            "folder": self.policy.display(root),
            "restored": restored,
            "skipped": skipped,
        }
