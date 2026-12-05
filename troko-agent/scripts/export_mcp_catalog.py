"""Export the configured MCP tools to a static catalog without keeping servers alive."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from troko_agent.config import Settings


def _get_value(obj: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        value = getattr(obj, name, None)
        if value is not None:
            return value
    return default


async def export_catalog(output: Path) -> None:
    settings = Settings()
    servers = [server for server in settings.load_mcp_servers() if server.enabled]

    catalog: dict[str, Any] = {
        "version": 1,
        "servers": [],
    }

    for cfg in servers:
        print(f"Discovering tools: {cfg.name}")

        env = os.environ.copy()
        if cfg.src is not None:
            env["PYTHONPATH"] = os.path.abspath(cfg.src)
        env.update(cfg.env)

        params = StdioServerParameters(
            command=os.path.abspath(cfg.venv),
            args=["-m", cfg.module],
            cwd=os.path.abspath(cfg.cwd),
            env=env,
        )

        async with AsyncExitStack() as stack:
            read, write = await stack.enter_async_context(stdio_client(params))
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()

            result = await session.list_tools()
            tools = []

            for tool in result.tools:
                annotations = getattr(tool, "annotations", None)
                destructive = (
                    getattr(annotations, "destructive_hint", None) is True
                    or getattr(annotations, "destructiveHint", None) is True
                )

                schema = _get_value(
                    tool,
                    "input_schema",
                    "inputSchema",
                    default={"type": "object", "properties": {}},
                )

                tools.append({
                    "name": tool.name,
                    "description": tool.description or "",
                    "input_schema": schema,
                    "destructive_hint": destructive,
                })

            catalog["servers"].append({
                "name": cfg.name,
                "module": cfg.module,
                "tools": tools,
            })

            print(f"  {len(tools)} tools discovered")

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(catalog, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    total = sum(len(server["tools"]) for server in catalog["servers"])
    print(f"\nCatalog exported: {output}")
    print(f"Servers: {len(catalog['servers'])}")
    print(f"Total tools: {total}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("tool_catalog.json"),
    )
    args = parser.parse_args()
    asyncio.run(export_catalog(args.output))


if __name__ == "__main__":
    main()
