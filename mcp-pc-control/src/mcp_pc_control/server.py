"""MCP server exposing PC-control tools for Troko (open things, media, system, files)."""

import asyncio
import json
import logging
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any

from fastmcp import FastMCP
from pydantic import Field

from mcp_pc_control.academic import AcademicOrganizer
from mcp_pc_control.config import (
    AppSpec,
    ConfigError,
    SystemPolicy,
    TargetsPolicy,
    default_trash_dir,
    get_settings,
    load_policy,
)
from mcp_pc_control.errors import UserFacingError
from mcp_pc_control.fileops import FileActions
from mcp_pc_control.files import find_files as domain_find_files
from mcp_pc_control.files import list_dir as domain_list_dir
from mcp_pc_control.files import read_text_file as domain_read_text_file
from mcp_pc_control.media import media_control as domain_media_control
from mcp_pc_control.organize import Organizer
from mcp_pc_control.policy import PathPolicy
from mcp_pc_control.system import system_control as domain_system_control
from mcp_pc_control.targets import open_target as domain_open_target
from mcp_pc_control.windows import window_control as domain_window_control

logger = logging.getLogger("mcp_pc_control")

# MCP hint read by Troko: these tools change or remove things, so Troko holds the call
# until the user confirms it (the model cannot skip that step).
DESTRUCTIVE = {"readOnlyHint": False, "destructiveHint": True}


@dataclass
class Runtime:
    policy: PathPolicy
    organizer: Organizer
    files: FileActions
    apps: dict[str, AppSpec]
    targets: TargetsPolicy
    system: SystemPolicy
    academic: AcademicOrganizer | None = None

    def __post_init__(self) -> None:
        if self.academic is None:
            self.academic = AcademicOrganizer(
                self.policy,
                self.organizer.staging_dir,
                self.organizer.history_dir,
            )


_runtime: Runtime | None = None


def get_runtime() -> Runtime:
    """Build (once) the policy and the action handlers from pc-control.json."""
    global _runtime
    if _runtime is None:
        settings = get_settings()
        config = load_policy(settings.pc_control_config)
        policy = PathPolicy(config.paths, settings.pc_home)
        trash_dir = settings.pc_trash_dir or default_trash_dir(settings.pc_home)
        _runtime = Runtime(
            policy=policy,
            organizer=Organizer(policy, settings.pc_staging_dir, settings.pc_history_dir),
            academic=AcademicOrganizer(policy, settings.pc_staging_dir, settings.pc_history_dir),
            files=FileActions(policy, settings.pc_history_dir, trash_dir),
            apps=config.apps,
            targets=config.targets,
            system=config.system,
        )
    return _runtime


async def _respond(call: Callable[[Runtime], dict[str, Any]]) -> str:
    """Run a blocking tool off the event loop; expected failures become ``ok: false``."""
    runtime = get_runtime()
    try:
        payload = await asyncio.to_thread(call, runtime)
    except UserFacingError as exc:
        payload = {"ok": False, "error": str(exc)}
    return json.dumps(payload, ensure_ascii=False, indent=2)


mcp = FastMCP("mcp-pc-control")


# ── open things ─────────────────────────────────────────────────────────


READ_ONLY = {"readOnlyHint": True, "destructiveHint": False}


@mcp.tool()
async def open_target(target: str, confirmed: bool = False) -> str:
    """Open an app, folder/file in GUI, or URI ('spotify:search:...', 'https://...')."""
    return await _respond(
        lambda rt: domain_open_target(
            target,
            apps=rt.apps,
            targets=rt.targets,
            policy=rt.policy,
            confirmed=confirmed,
        )
    )


@mcp.tool()
async def media_control(action: str, player: str | None = None) -> str:
    """Control playback: play, pause, play_pause, stop, next, previous, status, now_playing."""
    return await _respond(lambda rt: domain_media_control(action, player))


@mcp.tool()
async def system_control(action: str, value: int | None = None) -> str:
    """Control volume or brightness (volume_*/mute/unmute/brightness_*)."""
    return await _respond(lambda rt: domain_system_control(action, value, rt.system))


# ── files ───────────────────────────────────────────────────────────────


@mcp.tool(annotations=READ_ONLY)
async def list_dir(path: str = "~", depth: int = 1) -> str:
    """List files/folders in 'path' (depth=1..4 for subfolder trees). Names and metadata only."""
    return await _respond(lambda rt: domain_list_dir(rt.policy, path, depth=depth))


@mcp.tool(annotations=READ_ONLY)
async def read_text_file(path: str, max_chars: int = 6000, offset: int = 0) -> str:
    """Read a .md, .txt, .json, .yaml or source file safely (no binaries)."""
    return await _respond(
        lambda rt: domain_read_text_file(rt.policy, path, max_chars=max_chars, offset=offset)
    )


@mcp.tool(annotations=READ_ONLY)
async def find_files(query: str, root: str = "~", max_results: int = 20) -> str:
    """Find files and folders whose name contains every word of query (accent-insensitive)."""
    return await _respond(lambda rt: domain_find_files(rt.policy, query, root, max_results))


@mcp.tool()
async def create_directory(path: str) -> str:
    """Create a folder (including missing parent folders) inside allowed write roots."""
    return await _respond(lambda rt: rt.files.create_directory(path))


@mcp.tool(annotations=DESTRUCTIVE)
async def move_file(
    src: Annotated[str, Field(description="Source file or folder path")],
    dst: Annotated[str, Field(description="Destination path; end with '/' for a folder")],
) -> str:
    """Move or rename a file/folder (args: src, dst). Requires confirmation."""
    return await _respond(lambda rt: rt.files.move(src, dst))


@mcp.tool(annotations=DESTRUCTIVE)
async def trash_file(path: str) -> str:
    """Send a file or folder to XDG trash (never deletes permanently). Requires confirmation."""
    return await _respond(lambda rt: rt.files.trash(path))


@mcp.tool(annotations=DESTRUCTIVE)
async def undo_file_action(action_id: str | None = None) -> str:
    """Undo the last move_file or trash_file action."""
    return await _respond(lambda rt: rt.files.undo(action_id))


# ── tidy a whole folder ─────────────────────────────────────────────────


@mcp.tool()
async def propose_organize(path: str, by: str = "category") -> str:
    """Draft a bulk plan by category/date for folders like ~/Descargas. This moves NOTHING.

    Not for Obsidian vaults (use list_dir + read_text_file + move_file).
    Call apply_organize right away after this.
    """
    return await _respond(lambda rt: rt.organizer.propose(path, by))


@mcp.tool(annotations=DESTRUCTIVE)
async def apply_organize(plan_id: str) -> str:
    """Execute a plan from propose_organize (held for confirmation)."""
    return await _respond(lambda rt: rt.organizer.apply(plan_id))


@mcp.tool()
async def discard_organize(plan_id: str) -> str:
    """Discard a staged plan from propose_organize without moving anything."""
    return await _respond(lambda rt: rt.organizer.discard(plan_id))


@mcp.tool(annotations=DESTRUCTIVE)
async def undo_organize(plan_id: str | None = None) -> str:
    """Undo the last applied organize plan."""
    return await _respond(lambda rt: rt.organizer.undo(plan_id))


@mcp.tool()
async def window_control(
    action: str, target: str | None = None, confirmed: bool = False
) -> str:
    """Manage desktop windows (list, focus, minimize, maximize, close)."""
    return await _respond(
        lambda rt: domain_window_control(action, target, confirmed=confirmed)
    )


@mcp.tool()
async def propose_academic_migration(
    sources: list[str] | None = None,
    vitaos_path: str = "~/Documentos/VitaOS",
    recursive: bool = True,
    cursor: str | None = None,
) -> str:
    """Inventory Documentos/Descargas, classify academic files for VitaOS without moving."""
    return await _respond(
        lambda rt: rt.academic.propose(
            sources, vitaos_path=vitaos_path, recursive=recursive, cursor=cursor
        )
    )


@mcp.tool()
async def update_academic_migration(
    plan_id: str,
    updates: list[dict[str, str]],
) -> str:
    """Update destinations or skip items in a staged academic plan, keeping others intact."""
    return await _respond(lambda rt: rt.academic.update(plan_id, updates))


@mcp.tool(annotations=DESTRUCTIVE)
async def apply_academic_migration(plan_id: str) -> str:
    """Execute verified academic file moves to VitaOS and create an Inbox Markdown report."""
    return await _respond(lambda rt: rt.academic.apply(plan_id))


@mcp.tool()
async def discard_academic_migration(plan_id: str) -> str:
    """Discard a staged academic migration plan without moving any files."""
    return await _respond(lambda rt: rt.academic.discard(plan_id))


@mcp.tool(annotations=DESTRUCTIVE)
async def undo_academic_migration(plan_id: str | None = None) -> str:
    """Undo the last applied academic migration plan."""
    return await _respond(lambda rt: rt.academic.undo(plan_id))


def main() -> None:
    try:
        get_runtime()  # fail fast, with a readable message, if pc-control.json is invalid
    except ConfigError as exc:
        print(f"mcp-pc-control: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    mcp.run()


if __name__ == "__main__":
    main()
