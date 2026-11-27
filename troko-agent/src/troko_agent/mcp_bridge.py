"""MCP client bridge — connects to MCP VitaOS and maps tools to Gemini."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from google.genai import types
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

if TYPE_CHECKING:
    from troko_agent.config import Settings

# JSON Schema type → Gemini Schema type string
_JSON_TO_GEMINI: dict[str, str] = {
    "string": "STRING",
    "number": "NUMBER",
    "integer": "INTEGER",
    "boolean": "BOOLEAN",
    "array": "ARRAY",
    "object": "OBJECT",
}


class MCPBridge:
    """Manages the MCP VitaOS server subprocess and tool execution."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._session: ClientSession | None = None
        self._tool_names: set[str] = set()
        self._stdio_ctx: Any = None
        self._session_ctx: Any = None

    # ── lifecycle ───────────────────────────────────────────────────────

    async def connect(self) -> list[types.Tool]:
        """Launch MCP server, initialise session, return Gemini tools."""
        # Use os.path.abspath (not Path.resolve) so .venv/bin/python symlink
        # is preserved and the target virtualenv activates properly.
        mcp_dir = os.path.abspath(self._settings.mcp_server_cwd)
        env = os.environ.copy()
        env["PYTHONPATH"] = os.path.abspath(self._settings.mcp_server_src)

        server_params = StdioServerParameters(
            command=os.path.abspath(self._settings.mcp_server_venv),
            args=["-m", self._settings.mcp_server_module],
            cwd=mcp_dir,
            env=env,
        )

        try:
            self._stdio_ctx = stdio_client(server_params)
            read, write = await self._stdio_ctx.__aenter__()

            self._session_ctx = ClientSession(read, write)
            self._session = await self._session_ctx.__aenter__()
            await self._session.initialize()

            result = await self._session.list_tools()
            self._tool_names = {t.name for t in result.tools}
            return self._map_tools(result.tools)
        except Exception:
            await self.close()
            raise

    async def close(self) -> None:
        """Shut down session and server subprocess."""
        try:
            if self._session_ctx is not None:
                ctx = self._session_ctx
                self._session_ctx = None
                await ctx.__aexit__(None, None, None)
        finally:
            self._session = None
            if self._stdio_ctx is not None:
                ctx = self._stdio_ctx
                self._stdio_ctx = None
                await ctx.__aexit__(None, None, None)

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
        if self._session is None:
            return "[ERROR] MCP session not initialised."
        if name not in self._tool_names:
            return f"[ERROR] Unknown tool: {name}"
        try:
            result = await self._session.call_tool(name, arguments)
            texts = [c.text for c in result.content if hasattr(c, "text")]
            body = "\n".join(texts) if texts else "(sin resultado)"
            if getattr(result, "is_error", False):
                return body if body.startswith("[ERROR]") else f"[ERROR] {body}"
            return body
        except Exception as exc:  # noqa: BLE001
            return f"[ERROR] Tool '{name}' failed: {exc}"
