"""Entrypoint wrapper for ``troko`` / ``python -m troko_agent.main``."""

from __future__ import annotations

from troko_agent.agent import TrokoAgent
from troko_agent.cli.app import (
    _cascade_summary,
    _startup_greeting,
    _text_input,
    _text_output,
    _tools_summary,
    main,
    run,
)
from troko_agent.config import ConfigError, Settings
from troko_agent.mcp.registry import ToolRegistry

# Keep clean alias for callers referencing MCPBridge.
MCPBridge = ToolRegistry

__all__ = [
    "ConfigError",
    "MCPBridge",
    "Settings",
    "ToolRegistry",
    "TrokoAgent",
    "_cascade_summary",
    "_startup_greeting",
    "_text_input",
    "_text_output",
    "_tools_summary",
    "main",
    "run",
]

if __name__ == "__main__":
    main()
