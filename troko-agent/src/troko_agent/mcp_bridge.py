"""MCP client bridge — connects to one or more MCP servers and maps their tools to Gemini."""

from __future__ import annotations

import logging
import os
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from google.genai import types
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

if TYPE_CHECKING:
    from troko_agent.config import MCPServerConfig, Settings

logger = logging.getLogger(__name__)

# JSON Schema type → Gemini Schema type string
_JSON_TO_GEMINI: dict[str, str] = {
    "string": "STRING",
    "number": "NUMBER",
    "integer": "INTEGER",
    "boolean": "BOOLEAN",
    "array": "ARRAY",
    "object": "OBJECT",
}


@dataclass
class _Connection:
    """A live session with one MCP server subprocess."""

    config: MCPServerConfig
    stack: AsyncExitStack
    session: ClientSession
    tools: list[Any] = field(default_factory=list)


def _is_destructive(tool: Any) -> bool:
    """True only if the server explicitly marked the tool with MCP's ``destructiveHint``.

    (MCP's own default for an unmarked tool is "destructive"; we read it strictly so
    that tools nobody annotated keep working without confirmation.)
    """
    annotations = getattr(tool, "annotations", None)
    if annotations is None:
        return False
    return (
        getattr(annotations, "destructive_hint", None) is True
        or getattr(annotations, "destructiveHint", None) is True
    )


def _describe(exc: BaseException) -> str:
    """Short, readable text for an exception (unwraps anyio/asyncio groups)."""
    if isinstance(exc, BaseExceptionGroup):
        return "; ".join(_describe(inner) for inner in exc.exceptions)
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


class MCPBridge:
    """Launches the configured MCP servers and routes Gemini tool calls to them."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        # Fail fast on a broken servers.json, before any subprocess starts.
        self._servers = settings.load_mcp_servers()
        self._connections: list[_Connection] = []
        # tool name exposed to Gemini -> (server connection, tool name on that server)
        self._routes: dict[str, tuple[_Connection, str]] = {}
        # exposed names of the tools their server marked as destructive
        self._confirm: set[str] = set()
        # server name -> why it could not start (filled by connect())
        self.failed_servers: dict[str, str] = {}

    # ── lifecycle ───────────────────────────────────────────────────────

    async def connect(self) -> list[types.Tool]:
        """Launch every enabled server and return their tools for Gemini.

        A server that fails to start is recorded in ``failed_servers`` and
        skipped, so the others keep working. Raises ``RuntimeError`` only when
        servers were enabled and none of them could start.
        """
        if self._connections:  # connecting again means reconnecting, never a second set
            await self.close()
        self.failed_servers = {}
        declarations: list[types.FunctionDeclaration] = []
        enabled = [server for server in self._servers if server.enabled]

        for cfg in enabled:
            try:
                conn = await self._open(cfg)
            except Exception as exc:  # noqa: BLE001
                self.failed_servers[cfg.name] = _describe(exc)
                logger.warning(
                    "MCP server %r failed to start: %s", cfg.name, self.failed_servers[cfg.name]
                )
                continue
            self._connections.append(conn)
            declarations.extend(self._register(conn))

        if enabled and not self._connections:
            details = "; ".join(f"{name}: {err}" for name, err in self.failed_servers.items())
            raise RuntimeError(f"No se pudo iniciar ningún servidor MCP ({details})")

        return [types.Tool(function_declarations=declarations)] if declarations else []

    async def _open(self, cfg: MCPServerConfig) -> _Connection:
        """Start one server subprocess and initialise its MCP session."""
        # os.path.abspath (not Path.resolve) so the .venv/bin/python symlink
        # is preserved and the target virtualenv activates properly.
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

        stack = AsyncExitStack()
        try:
            read, write = await stack.enter_async_context(stdio_client(params))
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            result = await session.list_tools()
            return _Connection(cfg, stack, session, list(result.tools))
        except BaseException:
            await stack.aclose()
            raise

    def _register(self, conn: _Connection) -> list[types.FunctionDeclaration]:
        """Expose *conn*'s tools to Gemini, prefixing names that are already taken."""
        exposed_declarations: list[types.FunctionDeclaration] = []
        destructive = {tool.name for tool in conn.tools if _is_destructive(tool)}
        for decl in self._map_tools(conn.tools)[0].function_declarations or []:
            original = decl.name or ""
            exposed = original
            if exposed in self._routes:
                exposed = f"{conn.config.name}__{original}"
                logger.warning(
                    "Tool %r already provided by another server; exposing %r as %r",
                    original, conn.config.name, exposed,
                )
            if exposed in self._routes:
                logger.warning(
                    "Skipping tool %r from %r: name still taken", original, conn.config.name
                )
                continue
            self._routes[exposed] = (conn, original)
            if original in destructive:
                self._confirm.add(exposed)
            exposed_declarations.append(
                decl if exposed == original else decl.model_copy(update={"name": exposed})
            )
        return exposed_declarations

    def requires_confirmation(self, name: str) -> bool:
        """Whether Troko must hold this tool call until the user confirms it."""
        return name in self._confirm

    async def close(self) -> None:
        """Shut down every session and server subprocess, last opened first."""
        connections, self._connections = self._connections, []
        self._routes = {}
        self._confirm = set()
        for conn in reversed(connections):
            try:
                await conn.stack.aclose()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Error closing MCP server %r: %s", conn.config.name, exc)

    # ── tool mapping ────────────────────────────────────────────────────

    def _map_tools(self, mcp_tools: list[Any]) -> list[types.Tool]:
        """Convert MCP tool schemas → ``google.genai.types.Tool`` list."""
        declarations: list[types.FunctionDeclaration] = []
        for tool in mcp_tools:
            # mcp>=2.x exposes `input_schema`; fallback to `inputSchema` for mocks/v1.
            raw_schema = getattr(tool, "input_schema", None)
            if raw_schema is None:
                raw_schema = getattr(tool, "inputSchema", None)
            params = self._convert_schema(raw_schema)
            declarations.append(
                types.FunctionDeclaration(
                    name=tool.name,
                    description=tool.description or "",
                    parameters=params,
                )
            )
        return [types.Tool(function_declarations=declarations)]

    def _convert_schema(self, schema: dict[str, Any] | None) -> types.Schema | None:
        """Convert a JSON Schema object dict to ``types.Schema``.

        Returns ``None`` for empty / parameter-less schemas so that
        ``FunctionDeclaration(parameters=None)`` is used.
        """
        if not schema:
            return None

        props = schema.get("properties")
        if not props:
            return None

        converted = {
            name: self._convert_property(prop)
            for name, prop in props.items()
        }

        return types.Schema(
            type="OBJECT",
            properties=converted,
            required=schema.get("required", []),
        )

    def _convert_property(self, prop: dict[str, Any]) -> types.Schema:
        """Convert a single JSON Schema property (including ``anyOf``/arrays)."""
        nullable = False
        effective = prop

        if "anyOf" in prop:
            variants = prop["anyOf"]
            nullable = any(v.get("type") == "null" for v in variants)
            effective = next(
                (v for v in variants if v.get("type") != "null"),
                {},
            )

        json_type = effective.get("type", "string")
        gemini_type = _JSON_TO_GEMINI.get(json_type, "STRING")

        kwargs: dict[str, Any] = {
            "type": gemini_type,
            "description": prop.get("description") or effective.get("description") or "",
        }
        if nullable:
            kwargs["nullable"] = True

        if gemini_type == "ARRAY" and "items" in effective:
            kwargs["items"] = self._convert_property(effective["items"])
        elif gemini_type == "OBJECT" and "properties" in effective:
            kwargs["properties"] = {
                k: self._convert_property(v)
                for k, v in effective["properties"].items()
            }
            if "required" in effective:
                kwargs["required"] = effective["required"]

        return types.Schema(**kwargs)

    # ── tool execution ──────────────────────────────────────────────────

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        """Execute an MCP tool.  Never raises — returns error strings."""
        if not self._connections:
            return "[ERROR] MCP session not initialised."
        route = self._routes.get(name)
        if route is None:
            return f"[ERROR] Unknown tool: {name}"
        conn, original_name = route
        try:
            result = await conn.session.call_tool(original_name, arguments)
            texts = [c.text for c in result.content if hasattr(c, "text")]
            body = "\n".join(texts) if texts else "(sin resultado)"
            if getattr(result, "is_error", False):
                return body if body.startswith("[ERROR]") else f"[ERROR] {body}"
            return body
        except Exception as exc:  # noqa: BLE001
            return f"[ERROR] Tool '{name}' failed: {exc}"
