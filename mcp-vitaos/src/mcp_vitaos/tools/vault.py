from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any

from mcp_vitaos.models.common import ObsidianAPIError, VitaOSToolError
from mcp_vitaos.models.vault import (
    ReadNoteInput,
    ReadNoteResult,
    VaultEntry,
    VaultListInput,
    VaultListResult,
)
from mcp_vitaos.obsidian_client import ObsidianClient

_SKIP_PREFIXES = (".obsidian", ".git", ".mcp_staging", ".trash", ".stfolder")
_BINARY_EXTENSIONS = frozenset(
    {
        ".pdf",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".zip",
        ".tar",
        ".gz",
        ".mp3",
        ".mp4",
        ".bin",
    }
)


def _normalize_vault_path(raw: str) -> str:
    clean = raw.strip().replace("\\", "/").strip("/")
    parts = PurePosixPath(clean).parts if clean else ()
    if any(part in ("..", ".") for part in parts):
        raise VitaOSToolError("vault", f"Invalid vault path: {raw!r}")
    if any(part.startswith(".") for part in parts):
        raise VitaOSToolError("vault", f"Access to hidden vault path denied: {raw!r}")
    return "/".join(parts)


async def list_vault(input: VaultListInput, client: ObsidianClient) -> VaultListResult:
    """List folders and notes in the Obsidian vault up to *depth*."""
    root = _normalize_vault_path(input.path)
    entries: list[VaultEntry] = []
    truncated = False

    async def _walk(folder: str, level: int) -> None:
        nonlocal truncated
        if truncated:
            return
        items: list[dict[str, Any]] = await client.list_directory(folder)
        sorted_items = sorted(
            items,
            key=lambda item: (
                item.get("type") != "folder",
                str(item.get("name", "")).casefold(),
            ),
        )
        for item in sorted_items:
            name = str(item.get("name", "")).strip("/")
            if not name or name.startswith(".") or name in _SKIP_PREFIXES:
                continue
            kind = "folder" if item.get("type") == "folder" else "file"
            rel_path = f"{folder}/{name}" if folder else name
            if len(entries) >= input.max_entries:
                truncated = True
                return
            entries.append(VaultEntry(name=name, path=rel_path, kind=kind))
            if kind == "folder" and level < input.depth:
                await _walk(rel_path, level + 1)
                if truncated:
                    return

    await _walk(root, 1)
    return VaultListResult(
        path=root or "/",
        depth=input.depth,
        count=len(entries),
        truncated=truncated,
        entries=entries,
    )


async def _resolve_note_path(raw_path: str, client: ObsidianClient) -> str | None:
    """Resolve a shorthand or differently cased note name inside the vault."""
    target = raw_path.strip().replace("\\", "/").lstrip("/")
    if not target:
        return None
    target_cf = target.casefold()
    target_stem = PurePosixPath(target).name.casefold()
    with_md = target_stem if target_stem.endswith(".md") else f"{target_stem}.md"

    candidates: list[str] = []
    primary_roots = (
        "",
        "00 System",
        "01 Inbox",
        "02 Direction",
        "03 Projects",
        "05 References",
    )
    extended_roots = (
        "04 Estudios",
        "06 Evidence",
        "07 Reviews",
        "99 Templates",
    )

    async def _scan_folder(folder: str, depth_left: int) -> None:
        try:
            items = await client.list_directory(folder)
        except ObsidianAPIError:
            return
        subfolders: list[str] = []
        for item in items:
            name = str(item.get("name", "")).strip("/")
            if not name or name.startswith(".") or name in _SKIP_PREFIXES:
                continue
            rel = f"{folder}/{name}" if folder else name
            if item.get("type") == "folder":
                if folder and depth_left > 1:
                    subfolders.append(rel)
                continue
            if rel.casefold() == target_cf or name.casefold() in (target_stem, with_md):
                candidates.append(rel)
        for sub in subfolders:
            await _scan_folder(sub, depth_left - 1)

    for root_folder in primary_roots:
        await _scan_folder(root_folder, 1)

    if not candidates:
        for root_folder in primary_roots:
            if root_folder:
                await _scan_folder(root_folder, 3)
        for root_folder in extended_roots:
            await _scan_folder(root_folder, 4)

    deduped = list(dict.fromkeys(candidates))
    if len(deduped) == 1:
        return deduped[0]
    if len(deduped) > 1:
        raise VitaOSToolError(
            "read_note",
            f"Multiple notes match {raw_path!r}: {', '.join(deduped[:5])}",
        )
    return None


async def read_note(input: ReadNoteInput, client: ObsidianClient) -> ReadNoteResult:
    """Read a Markdown or text note from the Obsidian vault."""
    clean_path = _normalize_vault_path(input.path)
    if not clean_path:
        raise VitaOSToolError("read_note", "Note path cannot be empty.")

    ext = PurePosixPath(clean_path).suffix.lower()
    if ext in _BINARY_EXTENSIONS:
        raise VitaOSToolError("read_note", f"Cannot read binary file as note: {clean_path}")

    resolved_path = clean_path
    try:
        content = await client.read_file(clean_path)
    except ObsidianAPIError as exc:
        if exc.status_code != 404:
            raise
        resolved = await _resolve_note_path(clean_path, client)
        if resolved is None:
            raise VitaOSToolError("read_note", f"Note not found in vault: {clean_path}") from exc
        resolved_path = resolved
        content = await client.read_file(resolved_path)

    total_chars = len(content)
    if input.offset >= total_chars and total_chars > 0:
        return ReadNoteResult(
            path=resolved_path,
            content="",
            offset=input.offset,
            returned_chars=0,
            total_chars=total_chars,
            truncated=False,
            next_offset=None,
        )

    end = input.offset + input.max_chars
    chunk = content[input.offset : end]
    truncated = end < total_chars
    return ReadNoteResult(
        path=resolved_path,
        content=chunk,
        offset=input.offset,
        returned_chars=len(chunk),
        total_chars=total_chars,
        truncated=truncated,
        next_offset=end if truncated else None,
    )
