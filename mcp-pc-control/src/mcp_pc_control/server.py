"""MCP server exposing PC-control tools for Troko (files, apps, safe organizing)."""

import asyncio
import json
import logging
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastmcp import FastMCP

from mcp_pc_control.apps import open_app as domain_open_app
from mcp_pc_control.config import AppSpec, ConfigError, get_settings, load_policy
from mcp_pc_control.errors import UserFacingError
from mcp_pc_control.files import find_files as domain_find_files
from mcp_pc_control.files import list_dir as domain_list_dir
from mcp_pc_control.organize import Organizer
from mcp_pc_control.policy import PathPolicy

logger = logging.getLogger("mcp_pc_control")


@dataclass
class Runtime:
    policy: PathPolicy
    organizer: Organizer
    apps: dict[str, AppSpec]


_runtime: Runtime | None = None


def get_runtime() -> Runtime:
    """Build (once) the policy, organizer and app table from pc-control.json."""
    global _runtime
    if _runtime is None:
        settings = get_settings()
        config = load_policy(settings.pc_control_config)
        policy = PathPolicy(config.paths, settings.pc_home)
        _runtime = Runtime(
            policy=policy,
            organizer=Organizer(policy, settings.pc_staging_dir, settings.pc_history_dir),
            apps=config.apps,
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


@mcp.tool()
async def open_app(name: str, confirmed: bool = False) -> str:
    """Open an application on the user's PC by its friendly name (e.g. 'obsidian', 'vscode').

    Only apps listed in the configuration can be opened. If the app is already running
    the result says so instead of opening a second copy. Use this when a VitaOS tool
    fails because Obsidian is closed: open it, then retry the tool.
    """
    return await _respond(lambda rt: domain_open_app(rt.apps, name, confirmed))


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


@mcp.tool()
async def propose_organize(path: str, by: str = "category") -> str:
    """Draft a plan to tidy a folder into sub-folders. This moves NOTHING.

    by='category' groups files by type (Imágenes, PDF, Documentos...); by='date' groups
    them by month. Summarize the plan to the user in one or two sentences and ask whether
    to apply it. Do NOT call apply_organize or discard_organize on your own.
    """
    return await _respond(lambda rt: rt.organizer.propose(path, by))


@mcp.tool()
async def apply_organize(plan_id: str) -> str:
    """Execute a plan from propose_organize. Call ONLY after the user explicitly confirmed it."""
    return await _respond(lambda rt: rt.organizer.apply(plan_id))


@mcp.tool()
async def discard_organize(plan_id: str) -> str:
    """Throw away a plan from propose_organize without moving anything."""
    return await _respond(lambda rt: rt.organizer.discard(plan_id))


@mcp.tool()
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
