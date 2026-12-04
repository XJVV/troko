"""MCP server exposing PC-control tools for Troko (open things, media, system, files)."""

import asyncio
import json
import logging
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastmcp import FastMCP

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
from mcp_pc_control.media import media_control as domain_media_control
from mcp_pc_control.organize import Organizer
from mcp_pc_control.policy import PathPolicy
from mcp_pc_control.system import system_control as domain_system_control
from mcp_pc_control.targets import open_target as domain_open_target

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


@mcp.tool()
async def open_target(target: str, confirmed: bool = False) -> str:
    """Open an app, a file/folder or a link on the user's PC.

    'target' can be an app name as people say it ('obsidian', 'spotify', 'calculadora'),
    a folder or document path ('~/Descargas', '~/Documentos/tesis.pdf') or a link
    ('https://...', 'spotify:search:bad bunny'). Installed apps are found by name; if several
    match, the result lists the options: ask the user which one. Use this when a VitaOS tool
    fails because Obsidian is closed: open it, then retry the tool.
    """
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
    """Control whatever is playing (Spotify, a browser video...).

    action: play, pause, play_pause, stop, next, previous, status, now_playing, list_players.
    'now_playing' returns artist, title and album. 'player' is optional (e.g. 'spotify').
    """
    return await _respond(lambda rt: domain_media_control(action, player))


@mcp.tool()
async def system_control(action: str, value: int | None = None) -> str:
    """Change the PC's volume or screen brightness.

    action: volume_get, volume_set, volume_up, volume_down, mute, unmute, toggle_mute,
    brightness_get, brightness_set, brightness_up, brightness_down.
    'value' is a percentage (0-100) for *_set, or the step for *_up / *_down.
    """
    return await _respond(lambda rt: domain_system_control(action, value, rt.system))


# ── files ───────────────────────────────────────────────────────────────


@mcp.tool()
async def list_dir(path: str = "~") -> str:
    """List the files and folders inside a folder (names only, never file contents).

    Use '~' for the home folder, e.g. '~/Descargas'. Hidden and protected items are omitted.
    """
    return await _respond(lambda rt: domain_list_dir(rt.policy, path))


@mcp.tool()
async def find_files(query: str, root: str = "~", max_results: int = 20) -> str:
    """Find files and folders whose NAME contains every word of the query (accent-insensitive).

    Searches inside 'root' (default: the home folder). Returns names and locations only.
    """
    return await _respond(lambda rt: domain_find_files(rt.policy, query, root, max_results))


@mcp.tool(annotations=DESTRUCTIVE)
async def move_file(src: str, dst: str) -> str:
    """Move or rename a file or folder.

    To move INTO a folder (even a new one) end 'dst' with '/', e.g. '~/Documentos/Facturas/'.
    Without the trailing slash 'dst' is the new full path of the file (a rename).
    Never overwrites. Needs the user's confirmation: call it directly and Troko will hold it
    and ask the user. Can be undone with undo_file_action.
    """
    return await _respond(lambda rt: rt.files.move(src, dst))


@mcp.tool(annotations=DESTRUCTIVE)
async def trash_file(path: str) -> str:
    """Send a file or folder to the trash (recoverable). Never deletes permanently.

    Needs the user's confirmation: call it directly and Troko will hold it and ask the user.
    Can be undone with undo_file_action.
    """
    return await _respond(lambda rt: rt.files.trash(path))


@mcp.tool(annotations=DESTRUCTIVE)
async def undo_file_action(action_id: str | None = None) -> str:
    """Undo the last move_file / trash_file (or the one with the given action_id)."""
    return await _respond(lambda rt: rt.files.undo(action_id))


# ── tidy a whole folder ─────────────────────────────────────────────────


@mcp.tool()
async def propose_organize(path: str, by: str = "category") -> str:
    """Draft a plan to tidy a folder into sub-folders. This moves NOTHING.

    by='category' groups files by type (Imágenes, PDF, Documentos...); by='date' groups
    them by month. After this, call apply_organize with the plan_id right away: Troko holds
    that call and asks the user to confirm. Call discard_organize if the user declines.
    """
    return await _respond(lambda rt: rt.organizer.propose(path, by))


@mcp.tool(annotations=DESTRUCTIVE)
async def apply_organize(plan_id: str) -> str:
    """Execute a plan from propose_organize. Troko asks the user to confirm before it runs."""
    return await _respond(lambda rt: rt.organizer.apply(plan_id))


@mcp.tool()
async def discard_organize(plan_id: str) -> str:
    """Throw away a plan from propose_organize without moving anything."""
    return await _respond(lambda rt: rt.organizer.discard(plan_id))


@mcp.tool(annotations=DESTRUCTIVE)
async def undo_organize(plan_id: str | None = None) -> str:
    """Put files back where they were after an applied plan (the latest one if no id given)."""
    return await _respond(lambda rt: rt.organizer.undo(plan_id))


def main() -> None:
    try:
        get_runtime()  # fail fast, with a readable message, if pc-control.json is invalid
    except ConfigError as exc:
        print(f"mcp-pc-control: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    mcp.run()


if __name__ == "__main__":
    main()
