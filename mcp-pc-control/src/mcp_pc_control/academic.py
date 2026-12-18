"""Intelligent academic file discovery, classification, migration, and Inbox reporting."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import time
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from mcp_pc_control.errors import PlanError, PolicyError
from mcp_pc_control.fsutil import (
    move_no_clobber,
    read_json,
    unique_path,
    write_json,
)
from mcp_pc_control.policy import PathPolicy, is_within
from mcp_pc_control.textutil import normalize_text

PLAN_TTL_SECONDS = 24 * 3600
MAX_SCAN_FILES = 2000
MAX_ZIP_XML_BYTES = 2 * 1024 * 1024
MAX_PREVIEW_CHARS = 3500
_PLAN_ID = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{6}$")
_SKIP_DIRS = frozenset(
    {"node_modules", "__pycache__", "site-packages", ".git", ".venv", ".obsidian"}
)
_PARTIAL_EXTENSIONS = frozenset({"part", "crdownload", "tmp", "download", "opdownload"})
_ACADEMIC_EXTENSIONS = frozenset(
    {
        "pdf",
        "doc",
        "docx",
        "odt",
        "rtf",
        "txt",
        "md",
        "ppt",
        "pptx",
        "odp",
        "key",
        "xls",
        "xlsx",
        "ods",
        "csv",
        "py",
        "ipynb",
        "c",
        "cpp",
        "java",
        "js",
        "ts",
        "sql",
        "pksz",
        "pkt",
    }
)
_TEXT_EXTENSIONS = frozenset(
    {"md", "txt", "py", "c", "cpp", "java", "js", "ts", "sql", "csv", "rtf"}
)
_STOPWORDS = frozenset(
    {
        "de",
        "del",
        "la",
        "las",
        "el",
        "los",
        "en",
        "y",
        "o",
        "para",
        "por",
        "con",
        "un",
        "una",
        "sobre",
        "al",
        "a",
        "the",
        "and",
        "of",
        "for",
        "in",
        "to",
        "pdf",
        "docx",
        "pptx",
        "doc",
        "ppt",
        "txt",
        "md",
        "py",
        "clase",
        "tarea",
        "archivo",
        "documento",
        "documentos",
        "descargas",
        "compressed",
        "final",
        "actualizado",
        "semana",
        "grupo",
        "record",
        "estudio",
        "project",
        "knowledge",
        "reference",
        "inbox",
        "c1",
        "c2",
        "c3",
        "01",
        "02",
        "03",
        "04",
        "05",
        "06",
        "07",
        "00",
        "99",
    }
)
_REFERENCE_HINT_TOKENS = frozenset(
    {"guia", "normas", "apa", "manual", "referencia", "bibliografia", "diccionario", "atlas"}
)


def _tokenize(text: str) -> set[str]:
    norm = normalize_text(text)
    tokens = {tok for tok in re.findall(r"[a-z0-9]{2,}", norm) if tok not in _STOPWORDS}
    expanded = set(tokens)
    for tok in tokens:
        if len(tok) > 4 and tok.endswith("es"):
            expanded.add(tok[:-2])
        elif len(tok) > 3 and tok.endswith("s"):
            expanded.add(tok[:-1])
    return expanded


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def _extract_docx_text(path: Path) -> str:
    with zipfile.ZipFile(path) as zf:
        if "word/document.xml" not in zf.namelist():
            return ""
        info = zf.getinfo("word/document.xml")
        if info.file_size > MAX_ZIP_XML_BYTES:
            return ""
        xml_bytes = zf.read(info)
    root = ET.fromstring(xml_bytes)
    parts = [elem.text for elem in root.iter() if elem.tag.endswith("}t") and elem.text]
    return " ".join(parts)[:MAX_PREVIEW_CHARS]


def _extract_pptx_text(path: Path) -> str:
    chunks: list[str] = []
    with zipfile.ZipFile(path) as zf:
        slides = sorted(
            name for name in zf.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", name)
        )[:15]
        for slide in slides:
            info = zf.getinfo(slide)
            if info.file_size > MAX_ZIP_XML_BYTES:
                continue
            root = ET.fromstring(zf.read(info))
            texts = [el.text for el in root.iter() if el.tag.endswith("}t") and el.text]
            if texts:
                chunks.append(" ".join(texts))
            if sum(len(c) for c in chunks) >= MAX_PREVIEW_CHARS:
                break
    return " ".join(chunks)[:MAX_PREVIEW_CHARS]


def _extract_ipynb_text(path: Path) -> str:
    if path.stat().st_size > MAX_ZIP_XML_BYTES:
        return ""
    data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    cells = data.get("cells")
    if not isinstance(cells, list):
        return ""
    parts: list[str] = []
    for cell in cells[:20]:
        if isinstance(cell, dict):
            src = cell.get("source", [])
            if isinstance(src, list):
                parts.append("".join(str(x) for x in src))
            elif isinstance(src, str):
                parts.append(src)
    return "\n".join(parts)[:MAX_PREVIEW_CHARS]


def _extract_pdf_text(path: Path) -> str:
    if shutil.which("pdftotext"):
        try:
            proc = subprocess.run(
                ["pdftotext", "-f", "1", "-l", "3", "-enc", "UTF-8", str(path), "-"],
                shell=False,
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()[:MAX_PREVIEW_CHARS]
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        raw = path.read_bytes()[:65536]
        text = raw.decode("latin-1", errors="ignore")
        meta = re.findall(r"/(?:Title|Subject|Author|Keywords)\s*\(([^)]{2,120})\)", text)
        return " ".join(meta)[:MAX_PREVIEW_CHARS]
    except OSError:
        return ""


def extract_safe_preview(path: Path) -> tuple[str, str | None]:
    """Safely extract bounded preview text from supported academic file formats."""
    ext = path.suffix.lstrip(".").lower()
    try:
        if ext in _TEXT_EXTENSIONS:
            with open(path, "rb") as fh:
                raw = fh.read(16384)
            if b"\x00" in raw:
                return "", "archivo con bytes nulos"
            return raw.decode("utf-8", errors="replace")[:MAX_PREVIEW_CHARS], None
        if ext == "docx":
            return _extract_docx_text(path), None
        if ext == "pptx":
            return _extract_pptx_text(path), None
        if ext == "ipynb":
            return _extract_ipynb_text(path), None
        if ext == "pdf":
            return _extract_pdf_text(path), None
    except Exception as exc:  # noqa: BLE001
        return "", f"no se pudo analizar contenido ({type(exc).__name__})"
    return "", None


def _is_vitaos_root(path: Path) -> bool:
    if not path.is_dir():
        return False
    if os.path.lexists(path / ".obsidian"):
        return True
    known = {"00 system", "01 inbox", "03 projects", "04 estudios", "05 references"}
    try:
        names = {e.name.casefold() for e in os.scandir(path) if e.is_dir(follow_symlinks=False)}
    except OSError:
        return False
    return len(names & known) >= 2


def _discover_vitaos_targets(vitaos_root: Path) -> list[dict[str, Any]]:
    """Build real classification targets from the user's actual VitaOS folders & notes."""
    targets: list[dict[str, Any]] = []

    def _folder_tokens(folder: Path, rel: str) -> set[str]:
        tokens = _tokenize(rel.replace("/", " "))
        try:
            for entry in os.scandir(folder):
                if (
                    entry.is_file(follow_symlinks=False)
                    and entry.name.endswith(".md")
                    and not entry.name.startswith(".")
                ):
                    tokens |= _tokenize(entry.name[:-3])
        except OSError:
            pass
        return tokens

    # 1) 04 Estudios/ -> leaf course / subject directories
    estudios_dir = vitaos_root / "04 Estudios"
    if estudios_dir.is_dir():
        for dirpath, dirnames, filenames in os.walk(estudios_dir, followlinks=False):
            here = Path(dirpath)
            dirnames[:] = sorted(
                d for d in dirnames if not d.startswith(".") and d not in _SKIP_DIRS
            )
            if here == estudios_dir:
                continue
            rel = here.relative_to(vitaos_root).as_posix()
            # Treat folders with files OR leaf directories (at depth >= 2 under 04 Estudios)
            # as real academic subject/course targets.
            depth_under_estudios = len(here.relative_to(estudios_dir).parts)
            is_leaf = not dirnames
            has_notes = any(f.endswith(".md") and not f.startswith(".") for f in filenames)
            if is_leaf or (depth_under_estudios >= 2 and has_notes):
                tokens = _folder_tokens(here, rel)
                # Use leaf name tokens strongly (weight in scoring)
                leaf_tokens = _tokenize(here.name)
                targets.append(
                    {
                        "rel": rel,
                        "kind": "study",
                        "label": here.name,
                        "leaf_tokens": sorted(leaf_tokens),
                        "tokens": sorted(tokens),
                    }
                )

    # 2) 03 Projects/ -> project directories and Project - *.md notes
    projects_dir = vitaos_root / "03 Projects"
    if projects_dir.is_dir():
        try:
            for entry in sorted(os.scandir(projects_dir), key=lambda e: e.name.casefold()):
                if entry.name.startswith("."):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    rel = f"03 Projects/{entry.name}"
                    tokens = _folder_tokens(Path(entry.path), rel)
                    targets.append(
                        {
                            "rel": rel,
                            "kind": "project",
                            "label": entry.name,
                            "leaf_tokens": sorted(_tokenize(entry.name)),
                            "tokens": sorted(tokens),
                        }
                    )
                elif entry.is_file(follow_symlinks=False) and entry.name.endswith(".md"):
                    stem = entry.name[:-3]
                    proj_name = (
                        stem[len("Project - ") :] if stem.startswith("Project - ") else stem
                    )
                    rel = f"03 Projects/{proj_name}"
                    targets.append(
                        {
                            "rel": rel,
                            "kind": "project",
                            "label": proj_name,
                            "leaf_tokens": sorted(_tokenize(proj_name)),
                            "tokens": sorted(_tokenize(proj_name)),
                        }
                    )
        except OSError:
            pass

    # 3) 05 References/ -> general reference fallback target (only for explicit reference docs)
    refs_dir = vitaos_root / "05 References"
    if refs_dir.is_dir():
        targets.append(
            {
                "rel": "05 References",
                "kind": "reference",
                "label": "05 References",
                "leaf_tokens": sorted(_REFERENCE_HINT_TOKENS),
                "tokens": sorted(_REFERENCE_HINT_TOKENS),
            }
        )

    return targets


def _index_vitaos_files(
    vitaos_root: Path,
) -> tuple[dict[str, list[Path]], dict[str, Path]]:
    """Index existing VitaOS files by (size -> paths) and relative path -> real path."""
    by_size: dict[int, list[Path]] = {}
    by_rel: dict[str, Path] = {}
    for dirpath, dirnames, filenames in os.walk(vitaos_root, followlinks=False):
        here = Path(dirpath)
        dirnames[:] = [
            d for d in dirnames if not d.startswith(".") and d not in _SKIP_DIRS
        ]
        for fname in filenames:
            if fname.startswith("."):
                continue
            fpath = here / fname
            if fpath.is_symlink():
                continue
            try:
                size = fpath.stat().st_size
            except OSError:
                continue
            by_size.setdefault(size, []).append(fpath)
            by_rel[fpath.relative_to(vitaos_root).as_posix()] = fpath
    return by_size, by_rel


def _classify_item(
    name: str,
    ext: str,
    preview: str,
    targets: list[dict[str, Any]],
) -> dict[str, Any]:
    """Classify one academic file strictly against real VitaOS targets (no assumptions)."""
    name_tokens = _tokenize(Path(name).stem)
    content_tokens = _tokenize(preview)
    all_tokens = name_tokens | content_tokens

    scored: list[tuple[float, dict[str, Any], list[str]]] = []
    for target in targets:
        leaf_set = set(target["leaf_tokens"])
        all_set = set(target["tokens"])
        if not leaf_set and not all_set:
            continue

        if target["kind"] == "reference":
            ref_hits = sorted(all_tokens & _REFERENCE_HINT_TOKENS)
            if ref_hits:
                score = 0.45 + 0.15 * min(len(ref_hits), 3)
                scored.append((round(score, 3), target, ref_hits))
            continue

        leaf_name_hits = name_tokens & leaf_set
        leaf_content_hits = content_tokens & leaf_set
        extra_hits = all_tokens & (all_set - leaf_set)
        if not leaf_name_hits and not leaf_content_hits and len(extra_hits) < 2:
            continue

        leaf_denom = max(1, min(len(leaf_set), 4))
        score = (
            0.70 * (len(leaf_name_hits) / leaf_denom)
            + 0.45 * (len(leaf_content_hits) / leaf_denom)
            + 0.12 * min(len(extra_hits), 3)
        )
        matched = sorted(leaf_name_hits | leaf_content_hits | extra_hits)
        if score > 0:
            scored.append((round(min(score, 0.99), 3), target, matched))

    scored.sort(key=lambda item: (-item[0], item[1]["rel"]))
    if not scored:
        return {
            "status": "ambiguous",
            "destination_rel": None,
            "confidence": 0.0,
            "confidence_level": "ambiguous",
            "reason": (
                "No encontré relación clara con ningún curso, proyecto o referencia de VitaOS; "
                "prefiero no adivinar la categoría."
            ),
            "candidates": [t["rel"] for t in targets[:6]],
        }

    top_score, top_target, top_hits = scored[0]
    runner_score = scored[1][0] if len(scored) > 1 else 0.0
    margin = top_score - runner_score

    # Special strictness for code files (.py, .js, etc.) without explicit course/project match
    if ext in {"py", "ipynb", "c", "cpp", "java", "js", "ts", "sql"} and (
        top_score < 0.55 or margin < 0.15
    ):
        return {
            "status": "ambiguous",
            "destination_rel": None,
            "confidence": top_score,
            "confidence_level": "ambiguous",
            "reason": (
                f"El archivo de código '{name}' no menciona de forma inequívoca a qué curso "
                "o proyecto pertenece (no asumo Ingeniería en Sistemas por defecto)."
            ),
            "candidates": [t["rel"] for _, t, _ in scored[:4]],
        }

    if top_score < 0.42 or (len(scored) > 1 and margin < 0.12):
        tied = ", ".join(t["rel"] for _, t, _ in scored[:3])
        return {
            "status": "ambiguous",
            "destination_rel": None,
            "confidence": top_score,
            "confidence_level": "ambiguous",
            "reason": f"Coincidencia insuficiente o empate entre destinos ({tied}).",
            "candidates": [t["rel"] for _, t, _ in scored[:4]],
        }

    level = "high" if top_score >= 0.72 else "medium"
    return {
        "status": "planned",
        "destination_rel": top_target["rel"],
        "confidence": top_score,
        "confidence_level": level,
        "reason": f"Coincidencia con '{top_target['rel']}' (términos: {', '.join(top_hits[:5])}).",
        "candidates": [t["rel"] for _, t, _ in scored[:3]],
    }


class AcademicOrganizer:
    """Safe, staged, reversible academic migration into a real VitaOS vault."""

    def __init__(
        self,
        policy: PathPolicy,
        staging_dir: Path,
        history_dir: Path,
        *,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.policy = policy
        self.staging_dir = Path(staging_dir) / "academic"
        self.history_dir = Path(history_dir) / "academic"
        self._now = now

    @staticmethod
    def _check_id(plan_id: str) -> str:
        cleaned = (plan_id or "").strip()
        if not _PLAN_ID.match(cleaned):
            raise PlanError("Identificador de plan académico no válido.")
        return cleaned

    def _staged(self, plan_id: str) -> Path:
        return self.staging_dir / f"{self._check_id(plan_id)}.json"

    def _history(self, plan_id: str) -> Path:
        return self.history_dir / f"{self._check_id(plan_id)}.json"

    def _new_id(self) -> str:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(self._now()))
        return f"{stamp}-{secrets.token_hex(3)}"

    def _cleanup_expired(self, now: float) -> None:
        if not self.staging_dir.is_dir():
            return
        for path in self.staging_dir.glob("*.json"):
            try:
                data = read_json(path)
                if now - float(data.get("created_at", 0)) > PLAN_TTL_SECONDS:
                    path.unlink(missing_ok=True)
            except (PlanError, OSError, TypeError, ValueError):
                continue

    def _validate_vitaos_root(self, vitaos_path: str) -> Path:
        vitaos_root = self.policy.check_write(vitaos_path)
        if not _is_vitaos_root(vitaos_root):
            raise PlanError(
                f"'{self.policy.display(vitaos_root)}' no parece una bóveda VitaOS válida "
                "(faltan carpetas como 00 System, 01 Inbox, 04 Estudios, 05 References)."
            )
        return vitaos_root

    def _resolve_sources(self, sources: list[str] | None) -> list[Path]:
        raw_sources = sources or ["~/Documentos", "~/Descargas"]
        resolved: list[Path] = []
        for raw in raw_sources:
            path = self.policy.check_write(raw)
            if not path.is_dir():
                raise PlanError(f"No es una carpeta válida: {raw}")
            if path not in resolved:
                resolved.append(path)
        return resolved

    @staticmethod
    def _scan_scope_hash(sources: list[Path], vitaos_root: Path, recursive: bool) -> str:
        payload = json.dumps(
            {
                "sources": [str(p) for p in sources],
                "vitaos_root": str(vitaos_root),
                "recursive": recursive,
            },
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def _cursor_secret(self) -> bytes:
        """Load or atomically create the persistent HMAC key for inventory cursors."""
        self.history_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        key_path = self.history_dir / ".scan_cursor.key"
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(key_path, flags)
        except FileNotFoundError:
            key = secrets.token_bytes(32)
            create_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(key_path, create_flags, 0o600)
            except FileExistsError:
                fd = os.open(key_path, flags)
            else:
                try:
                    view = memoryview(key)
                    while view:
                        written = os.write(fd, view)
                        if written <= 0:
                            raise OSError("No se pudo persistir la clave HMAC del cursor.")
                        view = view[written:]
                    os.fsync(fd)
                finally:
                    os.close(fd)
                return key
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size != 32:
                raise PlanError("La clave de firma del cursor está dañada o no es válida.")
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                raise PlanError("La clave de firma del cursor no pertenece al usuario actual.")
            if st.st_mode & 0o077:
                raise PlanError("Los permisos de la clave de firma del cursor son inseguros.")
            key = os.read(fd, 33)
        finally:
            os.close(fd)
        if len(key) != 32:
            raise PlanError("La clave de firma del cursor está dañada o no es válida.")
        return key

    def _encode_scan_cursor(
        self, offset: int, sources: list[Path], vitaos_root: Path, recursive: bool
    ) -> str:
        raw = json.dumps(
            {
                "v": 2,
                "offset": offset,
                "scope": self._scan_scope_hash(sources, vitaos_root, recursive),
            },
            separators=(",", ":"),
        ).encode("utf-8")
        payload = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        signature = hmac.new(self._cursor_secret(), payload.encode("ascii"), hashlib.sha256).digest()
        encoded_signature = base64.urlsafe_b64encode(signature).decode("ascii").rstrip("=")
        return f"{payload}.{encoded_signature}"

    def _decode_scan_cursor(
        self, cursor: str, sources: list[Path], vitaos_root: Path, recursive: bool
    ) -> int:
        token = (cursor or "").strip()
        if not token:
            return 0
        try:
            payload, supplied_signature = token.split(".", 1)
            expected = hmac.new(
                self._cursor_secret(), payload.encode("ascii"), hashlib.sha256
            ).digest()
            padded_signature = supplied_signature + ("=" * ((4 - len(supplied_signature) % 4) % 4))
            actual = base64.urlsafe_b64decode(padded_signature.encode("ascii"))
            if not hmac.compare_digest(expected, actual):
                raise PlanError("Firma del cursor de inventario inválida; inicia un nuevo inventario.")
            padded = payload + ("=" * ((4 - len(payload) % 4) % 4))
            data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        except PlanError:
            raise
        except Exception as exc:
            raise PlanError("Cursor de inventario inválido o corrupto.") from exc
        if not isinstance(data, dict) or data.get("v") != 2:
            raise PlanError("Cursor de inventario no compatible.")
        if data.get("scope") != self._scan_scope_hash(sources, vitaos_root, recursive):
            raise PlanError(
                "El cursor corresponde a otra búsqueda o carpetas distintas; "
                "inicia un nuevo inventario."
            )
        offset = data.get("offset")
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise PlanError("Offset de cursor de inventario inválido.")
        return offset

    def _scan_sources(
        self,
        sources: list[Path],
        vitaos_root: Path,
        *,
        recursive: bool,
        cursor: str | None = None,
        max_scan_files: int = MAX_SCAN_FILES,
    ) -> dict[str, Any]:
        limit = max(1, min(int(max_scan_files), MAX_SCAN_FILES))
        offset = (
            self._decode_scan_cursor(cursor, sources, vitaos_root, recursive)
            if cursor
            else 0
        )

        candidates: list[Path] = []
        non_academic: list[dict[str, str]] = []
        seen: set[Path] = set()
        examined_in_batch = 0
        total_walked = 0
        has_more = False

        for root in sources:
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                here = Path(dirpath)
                if is_within(here, vitaos_root):
                    dirnames[:] = []
                    continue
                if recursive:
                    dirnames[:] = sorted(
                        d
                        for d in dirnames
                        if not d.startswith(".")
                        and d not in _SKIP_DIRS
                        and not self.policy.is_blocked(here / d)
                        and not is_within(here / d, vitaos_root)
                    )
                else:
                    dirnames[:] = []

                for fname in sorted(filenames, key=str.casefold):
                    fpath = here / fname
                    if fpath in seen:
                        continue
                    seen.add(fpath)

                    if total_walked < offset:
                        total_walked += 1
                        continue
                    if examined_in_batch >= limit:
                        has_more = True
                        break

                    total_walked += 1
                    examined_in_batch += 1

                    if fname.startswith("."):
                        non_academic.append(
                            {"path": self.policy.display(fpath), "reason": "oculto"}
                        )
                        continue
                    if fpath.is_symlink():
                        non_academic.append(
                            {"path": self.policy.display(fpath), "reason": "enlace simbólico"}
                        )
                        continue
                    if self.policy.is_blocked(fpath):
                        non_academic.append(
                            {"path": self.policy.display(fpath), "reason": "bloqueado por política"}
                        )
                        continue
                    ext = fpath.suffix.lstrip(".").lower()
                    if ext in _PARTIAL_EXTENSIONS:
                        non_academic.append(
                            {"path": self.policy.display(fpath), "reason": "descarga incompleta"}
                        )
                        continue
                    if ext not in _ACADEMIC_EXTENSIONS:
                        non_academic.append(
                            {
                                "path": self.policy.display(fpath),
                                "reason": f"extensión no académica (.{ext or 'sin'})",
                            }
                        )
                        continue
                    candidates.append(fpath)
                if has_more:
                    break
            if has_more:
                break

        next_cursor = (
            self._encode_scan_cursor(total_walked, sources, vitaos_root, recursive)
            if has_more
            else None
        )
        return {
            "candidates": candidates,
            "non_academic": non_academic,
            "scanned_files": examined_in_batch,
            "offset": offset,
            "cumulative_scanned": total_walked,
            "scan_limit": limit,
            "has_more": has_more,
            "incomplete_inventory": has_more,
            "inventory_status": "incomplete" if has_more else "complete",
            "next_cursor": next_cursor,
        }

    @staticmethod
    def _plan_summary(plan: dict[str, Any], policy: PathPolicy) -> dict[str, Any]:
        items = plan["items"]
        planned = [it for it in items if it["status"] == "planned"]
        ambiguous = [it for it in items if it["status"] == "ambiguous"]
        duplicates = [it for it in items if it["status"] == "duplicate"]
        conflicts = [it for it in items if it["status"] == "conflict"]
        excluded = [it for it in items if it["status"] == "excluded"]
        incomplete = bool(plan.get("incomplete_inventory", False))
        next_cursor = plan.get("next_cursor")
        scanned = int(plan.get("scanned_files", plan.get("total_found", 0)))
        scan_limit = plan.get("scan_limit", MAX_SCAN_FILES)
        warning = (
            f"INVENTARIO INCOMPLETO: se alcanzó el límite de {scan_limit} archivos "
            f"examinados ({scanned} en este lote). Quedan archivos pendientes por "
            "explorar; NO presentes este resultado como completo. "
            f"Usa cursor='{next_cursor}' para continuar."
            if incomplete
            else None
        )
        note = (
            warning
            if incomplete
            else (
                "NADA se ha movido todavía. Revisa los destinos, resuelve los ambiguos "
                "con update_academic_migration y confirma con apply_academic_migration."
            )
        )
        return {
            "ok": True,
            "plan_id": plan["plan_id"],
            "revision": plan.get("revision", 1),
            "vitaos_root": policy.display(Path(plan["vitaos_root"])),
            "sources": [policy.display(Path(s)) for s in plan["sources"]],
            "total_found": plan["total_found"],
            "scanned_files": scanned,
            "offset": int(plan.get("offset", 0)),
            "cumulative_scanned": int(plan.get("cumulative_scanned", scanned)),
            "scan_limit": int(plan.get("scan_limit", MAX_SCAN_FILES)),
            "inventory_status": "incomplete" if incomplete else "complete",
            "incomplete_inventory": incomplete,
            "has_more": bool(plan.get("has_more", False)),
            "pending_files_remaining": bool(plan.get("has_more", False)),
            "next_cursor": next_cursor,
            "inventory_warning": warning,
            "total_academic": len(items),
            "planned_count": len(planned),
            "ambiguous_count": len(ambiguous),
            "duplicates_count": len(duplicates),
            "conflicts_count": len(conflicts),
            "excluded_count": len(excluded),
            "non_academic_count": len(plan.get("non_academic", [])),
            "planned_moves": [
                {
                    "item_id": it["item_id"],
                    "filename": it["filename"],
                    "src": policy.display(Path(it["src"])),
                    "dst": policy.display(Path(it["dst"])),
                    "destination_rel": it["destination_rel"],
                    "confidence": it["confidence"],
                    "confidence_level": it["confidence_level"],
                    "reason": it["reason"],
                }
                for it in planned
            ],
            "ambiguous": [
                {
                    "item_id": it["item_id"],
                    "filename": it["filename"],
                    "src": policy.display(Path(it["src"])),
                    "reason": it["reason"],
                    "candidates": it["candidates"],
                }
                for it in ambiguous
            ],
            "duplicates": [
                {
                    "item_id": it["item_id"],
                    "filename": it["filename"],
                    "src": policy.display(Path(it["src"])),
                    "duplicate_of": it.get("duplicate_of"),
                }
                for it in duplicates
            ],
            "conflicts": [
                {
                    "item_id": it["item_id"],
                    "filename": it["filename"],
                    "src": policy.display(Path(it["src"])),
                    "dst": policy.display(Path(it["dst"])) if it.get("dst") else None,
                    "reason": it["reason"],
                }
                for it in conflicts
            ],
            "needs_clarification": bool(ambiguous),
            "note": note,
        }

    def propose(
        self,
        sources: list[str] | None = None,
        vitaos_path: str = "~/Documentos/VitaOS",
        recursive: bool = True,
        cursor: str | None = None,
        max_scan_files: int = MAX_SCAN_FILES,
    ) -> dict[str, Any]:
        """Inventory sources, inspect VitaOS, classify safely, detect duplicates/conflicts."""
        now = self._now()
        self._cleanup_expired(now)
        vitaos_root = self._validate_vitaos_root(vitaos_path)
        source_dirs = self._resolve_sources(sources)

        targets = _discover_vitaos_targets(vitaos_root)
        by_size, _ = _index_vitaos_files(vitaos_root)
        scan = self._scan_sources(
            source_dirs,
            vitaos_root,
            recursive=recursive,
            cursor=cursor,
            max_scan_files=max_scan_files,
        )
        candidates: list[Path] = scan["candidates"]
        non_academic: list[dict[str, str]] = scan["non_academic"]

        source_hashes: dict[str, str] = {}
        planned_dests: set[Path] = set()
        items: list[dict[str, Any]] = []

        for idx, src in enumerate(candidates, start=1):
            item_id = f"item-{idx:03d}"
            ext = src.suffix.lstrip(".").lower()
            stat = src.stat(follow_symlinks=False)
            sha = _sha256(src)
            preview, extract_err = extract_safe_preview(src)

            # Check duplicates against existing files inside VitaOS (same size -> same SHA-256)
            dup_match: str | None = None
            for existing in by_size.get(stat.st_size, []):
                try:
                    if _sha256(existing) == sha:
                        dup_match = existing.relative_to(vitaos_root).as_posix()
                        break
                except OSError:
                    continue

            if dup_match is not None:
                items.append(
                    {
                        "item_id": item_id,
                        "src": str(src),
                        "filename": src.name,
                        "extension": ext,
                        "size_bytes": stat.st_size,
                        "sha256": sha,
                        "status": "duplicate",
                        "destination_rel": None,
                        "dst": None,
                        "confidence": 1.0,
                        "confidence_level": "high",
                        "reason": f"Duplicado exacto (SHA-256) de '{dup_match}' en VitaOS.",
                        "duplicate_of": dup_match,
                        "candidates": [],
                        "extract_note": extract_err,
                    }
                )
                continue

            if sha in source_hashes:
                items.append(
                    {
                        "item_id": item_id,
                        "src": str(src),
                        "filename": src.name,
                        "extension": ext,
                        "size_bytes": stat.st_size,
                        "sha256": sha,
                        "status": "duplicate",
                        "destination_rel": None,
                        "dst": None,
                        "confidence": 1.0,
                        "confidence_level": "high",
                        "reason": (
                            f"Duplicado exacto de otro archivo en origen ({source_hashes[sha]})."
                        ),
                        "duplicate_of": source_hashes[sha],
                        "candidates": [],
                        "extract_note": extract_err,
                    }
                )
                continue
            source_hashes[sha] = self.policy.display(src)

            classification = _classify_item(src.name, ext, preview, targets)
            dest_rel = classification["destination_rel"]
            status = classification["status"]
            reason = classification["reason"]
            dst_str: str | None = None

            if status == "planned" and dest_rel:
                dest_folder = (vitaos_root / dest_rel)
                candidate_dst = dest_folder / src.name
                if os.path.lexists(candidate_dst) or candidate_dst in planned_dests:
                    # Same name already exists in target folder (different content -> conflict!)
                    status = "conflict"
                    reason = (
                        f"Ya existe '{src.name}' en '{dest_rel}' con otro contenido; "
                        "no se sobrescribirá."
                    )
                    dst_str = str(candidate_dst)
                else:
                    planned_dests.add(candidate_dst)
                    dst_str = str(candidate_dst)

            items.append(
                {
                    "item_id": item_id,
                    "src": str(src),
                    "filename": src.name,
                    "extension": ext,
                    "size_bytes": stat.st_size,
                    "sha256": sha,
                    "status": status,
                    "destination_rel": dest_rel,
                    "dst": dst_str,
                    "confidence": classification["confidence"],
                    "confidence_level": classification["confidence_level"],
                    "reason": reason,
                    "duplicate_of": None,
                    "candidates": classification["candidates"],
                    "extract_note": extract_err,
                }
            )

        plan_id = self._new_id()
        plan = {
            "plan_id": plan_id,
            "revision": 1,
            "created_at": now,
            "vitaos_root": str(vitaos_root),
            "sources": [str(p) for p in source_dirs],
            "total_found": len(candidates) + len(non_academic),
            "scanned_files": scan["scanned_files"],
            "offset": scan["offset"],
            "cumulative_scanned": scan["cumulative_scanned"],
            "scan_limit": scan["scan_limit"],
            "incomplete_inventory": scan["incomplete_inventory"],
            "inventory_status": scan["inventory_status"],
            "has_more": scan["has_more"],
            "next_cursor": scan["next_cursor"],
            "items": items,
            "non_academic": non_academic,
        }
        write_json(self._staged(plan_id), plan)
        return self._plan_summary(plan, self.policy)

    def _validate_dest_rel(self, vitaos_root: Path, raw_dest: str) -> tuple[str, Path]:
        cleaned = raw_dest.strip().replace("\\", "/")
        if cleaned.startswith(("~", "/")):
            candidate = self.policy.check_write(cleaned)
            if not is_within(candidate, vitaos_root) or candidate == vitaos_root:
                raise PlanError("El destino debe estar dentro de la bóveda VitaOS.")
            rel = candidate.relative_to(vitaos_root).as_posix()
        else:
            rel = cleaned.strip("/")
            parts = Path(rel).parts
            if not rel or any(p in ("", ".", "..") or p.startswith(".") for p in parts):
                raise PlanError(f"Ruta de destino inválida dentro de VitaOS: {raw_dest!r}")
            candidate = self.policy.check_write(str(vitaos_root / rel))
            if not is_within(candidate, vitaos_root):
                raise PlanError("El destino escapa de la bóveda VitaOS.")
        if os.path.islink(candidate) or (
            os.path.lexists(candidate) and not candidate.is_dir()
        ):
            raise PlanError(f"El destino '{rel}' no es una carpeta válida.")
        return rel, candidate

    def update(self, plan_id: str, updates: list[dict[str, Any]]) -> dict[str, Any]:
        """Update specific items in a staged plan while keeping unchanged items intact."""
        staged = self._staged(plan_id)
        if not staged.is_file():
            raise PlanError("No existe ese plan académico (¿ya se aplicó o se descartó?).")
        plan = read_json(staged)
        if self._now() - float(plan.get("created_at", 0)) > PLAN_TTL_SECONDS:
            staged.unlink(missing_ok=True)
            raise PlanError("El plan caducó (más de 24 horas). Genera uno nuevo.")
        if not updates:
            raise PlanError("Indica al menos una actualización para el plan.")

        vitaos_root = self._validate_vitaos_root(str(plan["vitaos_root"]))
        items: list[dict[str, Any]] = list(plan["items"])

        def _find_item(spec: dict[str, Any]) -> dict[str, Any]:
            target_id = str(spec.get("item_id") or "").strip()
            target_name = str(spec.get("filename") or spec.get("match") or "").strip().casefold()
            if target_id:
                for it in items:
                    if it["item_id"] == target_id:
                        return it
                raise PlanError(f"No encontré el ítem '{target_id}' en el plan.")
            if not target_name:
                raise PlanError("Cada actualización debe indicar 'item_id' o 'filename'.")
            exact = [it for it in items if it["filename"].casefold() == target_name]
            if len(exact) == 1:
                return exact[0]
            partial = [it for it in items if target_name in it["filename"].casefold()]
            if len(partial) == 1:
                return partial[0]
            if len(partial) > 1:
                raise PlanError(
                    f"Varios archivos coinciden con '{target_name}': "
                    + ", ".join(it["filename"] for it in partial[:5])
                )
            raise PlanError(f"No encontré ningún archivo '{target_name}' en el plan.")

        # Track destinations occupied by untouched planned items.
        taken_dsts = {
            Path(it["dst"])
            for it in items
            if it["status"] == "planned" and it.get("dst")
        }

        updated_ids: list[str] = []
        for spec in updates:
            if not isinstance(spec, dict):
                raise PlanError("Cada actualización debe ser un objeto JSON.")
            item = _find_item(spec)
            old_dst = Path(item["dst"]) if item.get("dst") else None
            if old_dst in taken_dsts:
                taken_dsts.discard(old_dst)

            action = str(spec.get("action") or "move").strip().lower()
            if action in {"skip", "exclude", "omit"}:
                item["status"] = "excluded"
                item["destination_rel"] = None
                item["dst"] = None
                item["reason"] = "Excluido explícitamente por el usuario."
                updated_ids.append(item["item_id"])
                continue

            raw_dest = str(spec.get("destination") or spec.get("dst") or "").strip()
            if not raw_dest:
                raise PlanError(
                    f"Falta 'destination' para actualizar '{item['filename']}'."
                )
            dest_rel, dest_folder = self._validate_dest_rel(vitaos_root, raw_dest)
            candidate_dst = dest_folder / item["filename"]
            if os.path.lexists(candidate_dst) or candidate_dst in taken_dsts:
                item["status"] = "conflict"
                item["destination_rel"] = dest_rel
                item["dst"] = str(candidate_dst)
                item["reason"] = f"Ya existe '{item['filename']}' en '{dest_rel}'; conflicto."
            else:
                item["status"] = "planned"
                item["destination_rel"] = dest_rel
                item["dst"] = str(candidate_dst)
                item["confidence"] = 1.0
                item["confidence_level"] = "high"
                item["reason"] = f"Clasificado explícitamente por el usuario en '{dest_rel}'."
                taken_dsts.add(candidate_dst)
            updated_ids.append(item["item_id"])

        plan["revision"] = int(plan.get("revision", 1)) + 1
        write_json(staged, plan)
        summary = self._plan_summary(plan, self.policy)
        summary["updated_items"] = updated_ids
        return summary

    def _ensure_dir(self, directory: Path) -> list[str]:
        if directory.is_dir():
            return []
        if os.path.lexists(directory):
            raise PlanError(f"El destino '{directory.name}' no es una carpeta.")
        self.policy.check_write(str(directory))
        missing: list[Path] = []
        cursor = directory
        while not os.path.lexists(cursor):
            missing.append(cursor)
            cursor = cursor.parent
        created: list[str] = []
        for folder in reversed(missing):
            os.mkdir(folder)
            created.append(str(folder))
        return created

    def _write_inbox_report(
        self,
        vitaos_root: Path,
        plan: dict[str, Any],
        moved: list[dict[str, Any]],
        not_moved: list[dict[str, Any]],
        duplicates: list[dict[str, Any]],
        conflicts: list[dict[str, Any]],
        errors: list[dict[str, Any]],
        pending_items: list[dict[str, Any]],
        uncertain_items: list[dict[str, Any]] | None = None,
    ) -> Path:
        inbox_dir = vitaos_root / "01 Inbox"
        self._ensure_dir(inbox_dir)
        today = time.strftime("%Y-%m-%d", time.localtime(self._now()))
        base_name = f"Inbox - Migración académica {today}.md"
        report_path = unique_path(inbox_dir / base_name, set())
        self.policy.check_write(str(report_path))

        uncertain_items = uncertain_items or []
        sources_md = "\n".join(
            f"- `{self.policy.display(Path(s))}`" for s in plan["sources"]
        )
        classified_total = len(moved) + len(errors) + len(pending_items) + len(uncertain_items)
        inv_incomplete = bool(plan.get("incomplete_inventory", False))
        scanned_count = int(plan.get("scanned_files", plan.get("total_found", 0)))
        inv_line = (
            f"- **Estado de inventario:** INCOMPLETO ({scanned_count} examinados en el lote; "
            "quedan archivos pendientes por explorar)"
            if inv_incomplete
            else f"- **Estado de inventario:** Completo ({scanned_count} archivos examinados)"
        )
        lines: list[str] = [
            "---",
            "type: inbox",
            "status: raw",
            f"captured: '{today}'",
            f"plan_id: '{plan['plan_id']}'",
            "---",
            "",
            f"# Informe de migración académica — {today}",
            "",
            f"**Fecha:** {datetime.fromtimestamp(self._now()).strftime('%Y-%m-%d %H:%M:%S')}",
            "**Objetivo:** Inventariar, clasificar y migrar material académico a VitaOS.",
            "",
            "## Carpetas examinadas",
            sources_md,
            "",
            "## Resumen cuantitativo",
            inv_line,
            f"- **Archivos encontrados:** {plan['total_found']}",
            f"- **Archivos académicos clasificados (planificados):** {classified_total}",
            f"- **Archivos movidos (verificados):** {len(moved)}",
            f"- **Archivos inciertos:** {len(uncertain_items)}",
            f"- **Archivos no movidos:** {len(not_moved)}",
            "",
            "## Origen, destino y motivo de clasificación",
        ]

        if moved:
            lines.append("| Archivo | Origen | Destino | Motivo | Verificado |")
            lines.append("|---|---|---|---|---|")
            for m in moved:
                src_disp = m.get("src_display") or self.policy.display(Path(str(m["src"])))
                dst_disp = m.get("dst_display") or self.policy.display(Path(str(m["dst"])))
                lines.append(
                    f"| {m['filename']} | `{src_disp}` | `{dst_disp}` "
                    f"| {m['reason']} | SHA-256 OK |"
                )
        else:
            lines.append("Ningún archivo fue movido.")

        lines.extend(["", "## Duplicados"])
        if duplicates:
            for d in duplicates:
                src_disp = self.policy.display(Path(d["src"]))
                lines.append(
                    f"- `{d['filename']}` ({src_disp}) → duplicado de `{d.get('duplicate_of')}`"
                )
        else:
            lines.append("Sin duplicados detectados.")

        lines.extend(["", "## Conflictos"])
        if conflicts:
            for c in conflicts:
                lines.append(
                    f"- `{c['filename']}` ({self.policy.display(Path(c['src']))}): {c['reason']}"
                )
        else:
            lines.append("Sin conflictos detectados.")

        lines.extend(["", "## Errores"])
        if errors or uncertain_items:
            for u in uncertain_items:
                err_msg = u.get("error") or "Requiere verificación manual."
                lines.append(f"- [INCIERTO] `{u['filename']}`: {err_msg}")
            for e in errors:
                lines.append(f"- `{e['filename']}`: {e['error']}")
        else:
            lines.append("Sin errores durante la ejecución.")

        lines.extend(["", "## Pendientes"])
        if pending_items:
            for p in pending_items:
                cands = ", ".join(p.get("candidates") or []) or "sin sugerencias"
                lines.append(
                    f"- `{p['filename']}` ({self.policy.display(Path(p['src']))}): {p['reason']} "
                    f"(candidatos: {cands})"
                )
        else:
            lines.append("No quedaron archivos académicos pendientes de clasificación.")

        lines.extend(
            [
                "",
                "## Operaciones recuperables",
                f"- **Plan ID:** `{plan['plan_id']}`",
                "- **Reversión:** usa `undo_academic_migration` con este `plan_id` "
                "para restaurar los archivos movidos.",
                "",
            ]
        )
        body = "\n".join(lines)
        with open(report_path, "x", encoding="utf-8") as fh:
            fh.write(body)
        return report_path

    @staticmethod
    def _reconcile_move_entry(entry: dict[str, Any]) -> bool:
        """Inspect disk for an interrupted 'moving'/'uncertain' entry without duplicating."""
        st = entry.get("status")
        if st not in {"moving", "uncertain"}:
            return False
        src = Path(str(entry["src"]))
        dst = Path(str(entry["dst"]))
        expected_sha = str(entry.get("sha256") or "")
        src_exists = os.path.lexists(src)
        dst_is_file = not os.path.islink(dst) and dst.is_file()
        dst_exists = os.path.lexists(dst)

        if not src_exists and dst_is_file:
            if not expected_sha or _sha256(dst) == expected_sha:
                entry["status"] = "moved"
                entry["verified"] = True
                entry["error"] = None
                return True
            entry["status"] = "uncertain"
            entry["verified"] = False
            entry["error"] = "El destino existe pero su SHA-256 no coincide; requiere verificación."
            return True

        if src.is_file() and not src.is_symlink() and not dst_exists:
            if not expected_sha or _sha256(src) == expected_sha:
                entry["status"] = "pending"
                entry["verified"] = False
                entry["interrupted_before_move"] = True
                entry["error"] = None
                return True

        entry["status"] = "uncertain"
        entry["verified"] = False
        entry["error"] = (
            "Estado incierto tras interrupción (origen y destino o estado en disco inconsistente)."
        )
        return True

    def _init_apply_record(
        self,
        plan: dict[str, Any],
        vitaos_root: Path,
        planned_items: list[dict[str, Any]],
    ) -> dict[str, Any]:
        moves: list[dict[str, Any]] = []
        for item in planned_items:
            src = Path(str(item["src"]))
            dst = Path(str(item["dst"]))
            moves.append(
                {
                    "item_id": item["item_id"],
                    "filename": item["filename"],
                    "src": str(src),
                    "dst": str(dst),
                    "src_display": self.policy.display(src),
                    "dst_display": self.policy.display(dst),
                    "sha256": item["sha256"],
                    "reason": item["reason"],
                    "status": "pending",
                    "verified": False,
                    "error": None,
                    "undo_status": "pending",
                    "undo_error": None,
                }
            )
        return {
            "plan_id": plan["plan_id"],
            "status": "running",
            "started_at": self._now(),
            "applied_at": self._now(),
            "vitaos_root": str(vitaos_root),
            "moves": moves,
            "created_dirs": [],
            "report_path": None,
            "undone_at": None,
            "undo_state": "none",
        }

    def apply(self, plan_id: str) -> dict[str, Any]:
        """Execute verified planned moves with per-step durable persistence and recovery."""
        staged = self._staged(plan_id)
        if not staged.is_file():
            raise PlanError("No existe ese plan académico (¿ya se aplicó o se descartó?).")
        plan = read_json(staged)
        if self._now() - float(plan.get("created_at", 0)) > PLAN_TTL_SECONDS:
            staged.unlink(missing_ok=True)
            raise PlanError("El plan caducó (más de 24 horas). Genera uno nuevo.")

        vitaos_root = self._validate_vitaos_root(str(plan["vitaos_root"]))
        items: list[dict[str, Any]] = list(plan["items"])
        planned_items = [it for it in items if it["status"] == "planned"]
        duplicates = [it for it in items if it["status"] == "duplicate"]
        conflicts = [it for it in items if it["status"] == "conflict"]
        pending_items = [it for it in items if it["status"] == "ambiguous"]
        excluded_items = [it for it in items if it["status"] == "excluded"]

        history_path = self._history(plan["plan_id"])
        if history_path.is_file():
            record = read_json(history_path)
            if record.get("undone_at") is not None:
                raise PlanError("Ese plan académico ya se deshizo previamente.")
            for entry in record.get("moves", []):
                self._reconcile_move_entry(entry)
            record["status"] = "running"
            record["resumed_at"] = self._now()
            write_json(history_path, record)
        else:
            record = self._init_apply_record(plan, vitaos_root, planned_items)
            write_json(history_path, record)

        for entry in record["moves"]:
            st = entry.get("status")
            # A failed move is retryable on an explicit subsequent apply().
            # Reconcile first so a move completed just before a crash is never repeated.
            if st == "failed":
                self._reconcile_move_entry(entry)
                if entry.get("status") == "failed":
                    entry["status"] = "pending"
                    entry["error"] = None
                    write_json(history_path, record)
                st = entry.get("status")
            if st in {"moved", "uncertain"}:
                continue

            src = Path(str(entry["src"]))
            dst = Path(str(entry["dst"]))
            try:
                if os.path.islink(src) or not os.path.isfile(src):
                    raise PlanError("El archivo de origen ya no existe o es un enlace simbólico.")
                self.policy.check_write(str(src))
                self.policy.check_write(str(dst))
                if self.policy.is_protected(src) or not is_within(dst, vitaos_root):
                    raise PolicyError("Ruta protegida o fuera de VitaOS.")
                if os.path.lexists(dst):
                    raise PlanError(f"Ya existe '{dst.name}' en el destino.")
                new_dirs = self._ensure_dir(dst.parent)
                for d in new_dirs:
                    if d not in record["created_dirs"]:
                        record["created_dirs"].append(d)

                entry["status"] = "moving"
                entry["started_at"] = self._now()
                write_json(history_path, record)

                move_no_clobber(src, dst)

                if os.path.lexists(src) or not dst.is_file() or _sha256(dst) != entry["sha256"]:
                    entry["status"] = "uncertain"
                    entry["verified"] = False
                    entry["error"] = "La verificación posterior al movimiento (SHA-256) falló."
                else:
                    entry["status"] = "moved"
                    entry["verified"] = True
                    entry["moved_at"] = self._now()
                    entry["error"] = None
                write_json(history_path, record)
            except (OSError, PlanError, PolicyError) as exc:
                if entry.get("status") == "moving":
                    self._reconcile_move_entry(entry)
                    if entry["status"] == "pending":
                        entry["status"] = "failed"
                        entry["error"] = str(exc)
                else:
                    entry["status"] = "failed"
                    entry["error"] = str(exc)
                write_json(history_path, record)

        moved = [m for m in record["moves"] if m.get("status") == "moved"]
        uncertain = [m for m in record["moves"] if m.get("status") == "uncertain"]
        errors = [
            {
                "item_id": m["item_id"],
                "filename": m["filename"],
                "src": m["src"],
                "error": m["error"] or "Error al mover.",
            }
            for m in record["moves"]
            if m.get("status") == "failed"
        ]

        not_moved = duplicates + conflicts + pending_items + excluded_items + errors + uncertain
        report_path = self._write_inbox_report(
            vitaos_root,
            plan,
            moved,
            not_moved,
            duplicates,
            conflicts,
            errors,
            pending_items,
            uncertain_items=uncertain,
        )

        record["applied_at"] = self._now()
        record["report_path"] = str(report_path)
        if uncertain:
            record["status"] = "partial"
        elif errors:
            record["status"] = "completed_with_errors" if moved else "failed"
        else:
            record["status"] = "completed"

        if not moved and not uncertain:
            for directory in reversed(record["created_dirs"]):
                try:
                    os.rmdir(directory)
                except OSError:
                    pass
            record["created_dirs"] = []

        write_json(history_path, record)
        # Keep the staged plan while recoverable failures remain so the user can retry
        # the same plan after fixing permissions, locks, or destination conflicts.
        if not errors and not uncertain:
            staged.unlink(missing_ok=True)
        return {
            "ok": True,
            "plan_id": plan["plan_id"],
            "status": record["status"],
            "moved": len(moved),
            "not_moved": len(not_moved),
            "uncertain": len(uncertain),
            "duplicates": len(duplicates),
            "conflicts": len(conflicts),
            "pending": len(pending_items),
            "errors": errors,
            "report_path": self.policy.display(report_path),
            "can_undo": bool(moved),
            "moved_files": [
                {
                    "src": m.get("src_display") or self.policy.display(Path(m["src"])),
                    "dst": m.get("dst_display") or self.policy.display(Path(m["dst"])),
                }
                for m in moved
            ],
        }

    def recover(self, plan_id: str | None = None) -> dict[str, Any]:
        """Reconcile interrupted migration history against disk without duplicating moves."""
        if plan_id:
            path = self._history(plan_id)
            if not path.is_file():
                raise PlanError("No hay historial de ese plan académico.")
        else:
            running = []
            for p in self.history_dir.glob("*.json") if self.history_dir.is_dir() else []:
                try:
                    d = read_json(p)
                except PlanError:
                    continue
                if d.get("status") in {"running", "partial"}:
                    running.append((float(d.get("started_at", d.get("applied_at", 0))), p))
            if not running:
                raise PlanError("No hay migraciones académicas interrumpidas por recuperar.")
            running.sort(reverse=True)
            path = running[0][1]

        record = read_json(path)
        changed = False
        for entry in record.get("moves", []):
            if self._reconcile_move_entry(entry):
                changed = True

        moves = record.get("moves", [])
        moved = [m for m in moves if m.get("status") == "moved"]
        pending = [m for m in moves if m.get("status") == "pending"]
        uncertain = [m for m in moves if m.get("status") == "uncertain"]
        failed = [m for m in moves if m.get("status") == "failed"]

        if record.get("status") == "running":
            if uncertain or (moved and pending):
                record["status"] = "interrupted_partial"
            elif pending and not moved:
                record["status"] = "interrupted_none_moved"
            else:
                record["status"] = "completed" if not failed else "completed_with_errors"
            changed = True

        if changed:
            record["recovered_at"] = self._now()
            write_json(path, record)

        return {
            "ok": True,
            "plan_id": record["plan_id"],
            "status": record["status"],
            "moved": len(moved),
            "pending": len(pending),
            "uncertain": len(uncertain),
            "failed": len(failed),
            "can_resume": self._staged(record["plan_id"]).is_file() and bool(pending),
            "can_undo": any(
                m.get("status") == "moved" and m.get("undo_status", "pending") != "restored"
                for m in moves
            ),
            "uncertain_files": [
                {"filename": m["filename"], "error": m.get("error")} for m in uncertain
            ],
        }

    def discard(self, plan_id: str) -> dict[str, Any]:
        staged = self._staged(plan_id)
        if not staged.is_file():
            raise PlanError("No existe ese plan académico (¿ya se aplicó o se descartó?).")
        staged.unlink()
        return {"ok": True, "discarded": True, "plan_id": plan_id}

    def _latest_applied(self) -> Path:
        best: tuple[float, Path] | None = None
        for path in self.history_dir.glob("*.json") if self.history_dir.is_dir() else []:
            try:
                data = read_json(path)
            except PlanError:
                continue
            if data.get("undone_at") is not None:
                continue
            moves = data.get("moves", [])
            has_undoable = any(
                m.get("status", "moved") in {"moved", "moving"}
                and m.get("undo_status", "pending") != "restored"
                for m in moves
            )
            if not has_undoable:
                continue
            applied = float(data.get("applied_at", data.get("started_at", 0)))
            if best is None or applied > best[0]:
                best = (applied, path)
        if best is None:
            raise PlanError("No hay ningún plan académico aplicado que deshacer.")
        return best[1]

    @staticmethod
    def _reconcile_undo_entry(entry: dict[str, Any]) -> bool:
        """Reconcile an interrupted 'restoring' undo entry against disk without clobbering."""
        if entry.get("undo_status") != "restoring":
            return False
        src = Path(str(entry["src"]))
        dst = Path(str(entry["dst"]))
        expected_sha = str(entry.get("sha256") or "")
        src_is_file = not os.path.islink(src) and src.is_file()
        dst_exists = os.path.lexists(dst)

        if src_is_file and not dst_exists:
            if not expected_sha or _sha256(src) == expected_sha:
                entry["undo_status"] = "restored"
                entry["undo_error"] = None
                return True
        if not os.path.lexists(src) and not os.path.islink(dst) and dst.is_file():
            if not expected_sha or _sha256(dst) == expected_sha:
                entry["undo_status"] = "pending"
                entry["undo_error"] = None
                return True

        entry["undo_status"] = "error"
        entry["undo_error"] = "Estado incierto tras interrupción durante la reversión."
        return True

    def undo(self, plan_id: str | None = None) -> dict[str, Any]:
        """Restore moved files; sets undone_at only when zero items remain pending."""
        if plan_id:
            path = self._history(plan_id)
            if not path.is_file():
                raise PlanError("No hay historial de ese plan académico.")
        else:
            path = self._latest_applied()
        data = read_json(path)
        if data.get("undone_at") is not None:
            raise PlanError("Ese plan académico ya se deshizo.")

        moves: list[dict[str, Any]] = list(data.get("moves", []))
        changed = False
        for entry in moves:
            if "status" not in entry:
                entry["status"] = "moved"
                changed = True
            if self._reconcile_move_entry(entry):
                changed = True
            if self._reconcile_undo_entry(entry):
                changed = True
        if changed:
            write_json(path, data)

        restored_now = 0
        already_restored = 0
        skipped: list[dict[str, str]] = []
        conflicts: list[dict[str, str]] = []
        errors: list[dict[str, str]] = []

        for move in reversed(moves):
            move_status = move.get("status", "moved")
            if move_status != "moved":
                if move_status == "uncertain":
                    item = {
                        "file": Path(str(move["dst"])).name,
                        "reason": move.get("error") or "estado incierto",
                    }
                    skipped.append(item)
                    errors.append(item)
                continue

            if move.get("undo_status") == "restored":
                already_restored += 1
                continue

            src = self.policy.check_write(str(move["src"]))
            dst = self.policy.check_write(str(move["dst"]))
            if os.path.lexists(src):
                reason = "ya hay un archivo con ese nombre"
                move["undo_status"] = "conflict"
                move["undo_error"] = reason
                item = {"file": src.name, "reason": reason}
                skipped.append(item)
                conflicts.append(item)
                changed = True
                write_json(path, data)
            elif os.path.islink(dst) or not os.path.isfile(dst):
                reason = "ya no está en su nueva ubicación"
                move["undo_status"] = "missing"
                move["undo_error"] = reason
                item = {"file": dst.name, "reason": reason}
                skipped.append(item)
                errors.append(item)
                changed = True
                write_json(path, data)
            else:
                try:
                    self._ensure_dir(src.parent)
                    move["undo_status"] = "restoring"
                    move["undo_error"] = None
                    write_json(path, data)

                    move_no_clobber(dst, src)
                    expected_sha = str(move.get("sha256") or "")
                    if expected_sha and (not src.is_file() or _sha256(src) != expected_sha):
                        raise PlanError("SHA-256 inválido tras restaurar.")
                    move["undo_status"] = "restored"
                    move["undo_error"] = None
                    move["restored_at"] = self._now()
                    restored_now += 1
                    changed = True
                    write_json(path, data)
                except (OSError, PlanError) as exc:
                    if move.get("undo_status") == "restoring":
                        self._reconcile_undo_entry(move)
                        if move.get("undo_status") == "pending":
                            move["undo_status"] = "error"
                    else:
                        move["undo_status"] = "error"
                    reason = str(exc) if isinstance(exc, PlanError) else type(exc).__name__
                    move["undo_error"] = move.get("undo_error") or reason
                    item = {"file": dst.name, "reason": str(move["undo_error"])}
                    skipped.append(item)
                    errors.append(item)
                    changed = True
                    write_json(path, data)

        for created in reversed(data.get("created_dirs", [])):
            try:
                if not os.path.islink(created):
                    os.rmdir(created)
            except OSError:
                pass

        remaining_pending = [
            m
            for m in moves
            if m.get("status", "moved") == "moved" and m.get("undo_status") != "restored"
        ]
        uncertain_moves = [m for m in moves if m.get("status") == "uncertain"]

        if not remaining_pending and not uncertain_moves:
            data["undone_at"] = self._now()
            data["undo_state"] = "completed"
        else:
            data["undone_at"] = None
            data["undo_state"] = "partial"
            changed = True

        if changed or data.get("undone_at") is not None:
            write_json(path, data)

        return {
            "ok": True,
            "plan_id": data["plan_id"],
            "restored": restored_now,
            "already_restored": already_restored,
            "pending_restore": len(remaining_pending),
            "partial": bool(remaining_pending or uncertain_moves),
            "undone_at": data["undone_at"],
            "skipped": skipped,
            "conflicts": conflicts,
            "errors": errors,
        }
