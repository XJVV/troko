"""MCP client registry — discovers tools, compacts schemas, and emits ToolEvents."""

from __future__ import annotations

import json
import logging
import os
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from google.genai import types
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from pydantic import BaseModel

from troko_agent.core.events import EventBus, ToolEvent

if TYPE_CHECKING:
    from troko_agent.config import MCPServerConfig, Settings

logger = logging.getLogger(__name__)

_JSON_TO_GEMINI: dict[str, str] = {
    "string": "STRING",
    "number": "NUMBER",
    "integer": "INTEGER",
    "boolean": "BOOLEAN",
    "array": "ARRAY",
    "object": "OBJECT",
}

_COMPACT_DESC_MAX_CHARS = 120


@dataclass
class _Connection:
    """A live session with one MCP server subprocess."""

    config: MCPServerConfig
    stack: AsyncExitStack
    session: ClientSession
    tools: list[Any] = field(default_factory=list)


class ToolSpec(BaseModel):
    """Canonical representation of one discovered MCP tool."""

    exposed_name: str
    original_name: str
    server_name: str
    description: str = ""
    parameters_schema: dict[str, Any] | None = None
    requires_confirmation: bool = False


class ToolExecutionResult(BaseModel):
    """Structured outcome of invoking an MCP tool."""

    tool: str
    server: str
    output: str
    is_error: bool = False


def _is_destructive(tool: Any) -> bool:
    """True only if the server explicitly marked the tool with MCP's ``destructiveHint``."""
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


def _compact_description(text: str, max_chars: int = _COMPACT_DESC_MAX_CHARS) -> str:
    """Shorten verbose docstrings to their essential directive for tight TPM budgets."""
    cleaned = " ".join((text or "").split())
    if len(cleaned) <= max_chars:
        return cleaned
    first_sentence = cleaned.split(". ", 1)[0].strip()
    if 15 <= len(first_sentence) <= max_chars:
        return first_sentence.rstrip(".") + "."
    return cleaned[: max_chars - 1].rstrip() + "…"


def normalize_tool_name(name: str) -> str:
    """Strip an accidental ``functions/`` prefix emitted by some LLMs."""
    cleaned = name.strip()
    if cleaned.startswith("functions/"):
        return cleaned[len("functions/") :]
    return cleaned


def _summarize_output(output: str, *, max_chars: int = 160) -> str:
    compact = " ".join(output.split())
    if len(compact) <= max_chars:
        return compact
    return compact[: max_chars - 1] + "…"


class ToolRegistry:
    """Launches configured MCP servers, discovers all tools, and routes calls."""

    def __init__(self, settings: Settings, event_bus: EventBus | None = None) -> None:
        self._settings = settings
        self._bus = event_bus or EventBus()
        self._servers = settings.load_mcp_servers()
        self._connections: list[_Connection] = []
        self._routes: dict[str, tuple[_Connection, str]] = {}
        self._specs: dict[str, ToolSpec] = {}
        self._confirm: set[str] = set()
        self.failed_servers: dict[str, str] = {}

    @property
    def specs(self) -> dict[str, ToolSpec]:
        return dict(self._specs)

    @property
    def server_tool_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for spec in self._specs.values():
            counts[spec.server_name] = counts.get(spec.server_name, 0) + 1
        return counts

    # ── lifecycle ───────────────────────────────────────────────────────

    async def connect(self) -> list[types.Tool]:
        """Launch enabled MCP servers, discover all tools, and return Google declarations."""
        if self._connections:
            await self.close()
        self.failed_servers = {}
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
            self._register(conn)

        if enabled and not self._connections:
            details = "; ".join(f"{name}: {err}" for name, err in self.failed_servers.items())
            raise RuntimeError(f"No se pudo iniciar ningún servidor MCP ({details})")

        return self.to_google_tools()

    async def _open(self, cfg: MCPServerConfig) -> _Connection:
        """Start one server subprocess and initialise its MCP session."""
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

    def _register(self, conn: _Connection) -> list[ToolSpec]:
        """Register every tool from *conn*, prefixing only on cross-server collision."""
        registered: list[ToolSpec] = []
        for tool in conn.tools:
            original = getattr(tool, "name", "") or ""
            if not original:
                continue
            exposed = original
            if exposed in self._routes:
                exposed = f"{conn.config.name}__{original}"
                logger.warning(
                    "Tool %r already provided by another server; exposing %r as %r",
                    original,
                    conn.config.name,
                    exposed,
                )
            if exposed in self._routes:
                logger.warning(
                    "Skipping tool %r from %r: name still taken", original, conn.config.name
                )
                continue

            raw_schema = getattr(tool, "input_schema", None)
            if raw_schema is None:
                raw_schema = getattr(tool, "inputSchema", None)
            normalized_schema = self._normalize_object_schema(raw_schema)
            destructive = _is_destructive(tool)

            spec = ToolSpec(
                exposed_name=exposed,
                original_name=original,
                server_name=conn.config.name,
                description=(getattr(tool, "description", None) or "").strip(),
                parameters_schema=normalized_schema,
                requires_confirmation=destructive,
            )
            self._routes[exposed] = (conn, original)
            self._specs[exposed] = spec
            if destructive:
                self._confirm.add(exposed)
            registered.append(spec)
        return registered

    def requires_confirmation(self, name: str) -> bool:
        return normalize_tool_name(name) in self._confirm

    def server_for(self, name: str) -> str:
        spec = self._specs.get(normalize_tool_name(name))
        return spec.server_name if spec else "unknown"

    async def close(self) -> None:
        """Shut down every session and server subprocess, last opened first."""
        connections, self._connections = self._connections, []
        self._routes = {}
        self._specs = {}
        self._confirm = set()
        for conn in reversed(connections):
            try:
                await conn.stack.aclose()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Error closing MCP server %r: %s", conn.config.name, exc)

    # ── canonical schema normalization & provider serializers ───────────

    def _normalize_object_schema(self, schema: dict[str, Any] | None) -> dict[str, Any] | None:
        if not schema or not isinstance(schema, dict):
            return None
        props = schema.get("properties")
        if not props or not isinstance(props, dict):
            return None
        clean_props = {
            name: self._normalize_property(prop)
            for name, prop in props.items()
            if isinstance(prop, dict)
        }
        if not clean_props:
            return None
        out: dict[str, Any] = {"type": "object", "properties": clean_props}
        required = [r for r in (schema.get("required") or []) if r in clean_props]
        if required:
            out["required"] = required
        return out

    def _normalize_property(self, prop: dict[str, Any]) -> dict[str, Any]:
        nullable = False
        effective = prop

        if "anyOf" in prop and isinstance(prop["anyOf"], list):
            variants = prop["anyOf"]
            nullable = any(isinstance(v, dict) and v.get("type") == "null" for v in variants)
            effective = next(
                (v for v in variants if isinstance(v, dict) and v.get("type") != "null"),
                {},
            )

        raw_type = effective.get("type", "string")
        if isinstance(raw_type, list):
            nullable = nullable or ("null" in raw_type)
            json_type = next((t for t in raw_type if t != "null"), "string")
        else:
            json_type = str(raw_type).lower()

        out: dict[str, Any] = {"type": json_type}
        if nullable:
            out["nullable"] = True

        desc = (prop.get("description") or effective.get("description") or "").strip()
        if desc:
            out["description"] = desc

        enum_vals = effective.get("enum") or prop.get("enum")
        if isinstance(enum_vals, list) and enum_vals:
            out["enum"] = enum_vals

        if json_type == "array":
            items = effective.get("items")
            out["items"] = (
                self._normalize_property(items)
                if isinstance(items, dict)
                else {"type": "string"}
            )
        elif json_type == "object" and isinstance(effective.get("properties"), dict):
            nested_props = {
                k: self._normalize_property(v)
                for k, v in effective["properties"].items()
                if isinstance(v, dict)
            }
            if nested_props:
                out["properties"] = nested_props
                req = [r for r in (effective.get("required") or []) if r in nested_props]
                if req:
                    out["required"] = req

        return out

    def _schema_to_gemini(self, node: dict[str, Any]) -> types.Schema:
        json_type = str(node.get("type", "string")).lower()
        gemini_type = _JSON_TO_GEMINI.get(json_type, "STRING")
        kwargs: dict[str, Any] = {"type": gemini_type}

        if node.get("description"):
            kwargs["description"] = node["description"]
        if node.get("nullable") is True:
            kwargs["nullable"] = True
        if node.get("enum"):
            kwargs["enum"] = [str(v) for v in node["enum"]]

        if gemini_type == "ARRAY":
            items = node.get("items") or {"type": "string"}
            kwargs["items"] = self._schema_to_gemini(items)
        elif gemini_type == "OBJECT" and node.get("properties"):
            kwargs["properties"] = {
                k: self._schema_to_gemini(v) for k, v in node["properties"].items()
            }
            if node.get("required"):
                kwargs["required"] = list(node["required"])

        return types.Schema(**kwargs)

    def _convert_schema(self, schema: dict[str, Any] | None) -> types.Schema | None:
        normalized = self._normalize_object_schema(schema)
        if not normalized:
            return None
        return self._schema_to_gemini(normalized)

    def to_google_tools(self) -> list[types.Tool]:
        """Build ``google.genai.types.Tool`` declarations from discovered specs."""
        if not self._specs:
            return []
        declarations = [
            types.FunctionDeclaration(
                name=spec.exposed_name,
                description=spec.description or spec.exposed_name,
                parameters=self._schema_to_gemini(spec.parameters_schema)
                if spec.parameters_schema
                else None,
            )
            for spec in self._specs.values()
        ]
        return [types.Tool(function_declarations=declarations)]

    def _schema_to_openai(self, node: dict[str, Any], *, compact: bool) -> dict[str, Any]:
        json_type = str(node.get("type", "string")).lower()
        out: dict[str, Any] = {
            "type": [json_type, "null"] if node.get("nullable") else json_type
        }
        if not compact and node.get("description"):
            out["description"] = node["description"]
        elif compact and node.get("description"):
            short = _compact_description(str(node["description"]), max_chars=70)
            if short:
                out["description"] = short
        if node.get("enum"):
            out["enum"] = list(node["enum"])
        if json_type == "array":
            out["items"] = self._schema_to_openai(
                node.get("items") or {"type": "string"}, compact=compact
            )
        elif json_type == "object":
            props = node.get("properties") or {}
            out["properties"] = {
                k: self._schema_to_openai(v, compact=compact) for k, v in props.items()
            }
            if node.get("required"):
                out["required"] = list(node["required"])
        return out

    def to_openai_tools(self, *, compact: bool = True) -> list[dict[str, Any]]:
        """Build OpenAI/Groq tool payloads, compacting schemas to save TPM tokens."""
        tools_payload: list[dict[str, Any]] = []
        for spec in self._specs.values():
            params = (
                self._schema_to_openai(spec.parameters_schema, compact=compact)
                if spec.parameters_schema
                else {"type": "object", "properties": {}}
            )
            desc = (
                _compact_description(spec.description)
                if compact
                else spec.description
            )
            tools_payload.append(
                {
                    "type": "function",
                    "function": {
                        "name": spec.exposed_name,
                        "description": desc,
                        "parameters": params,
                    },
                }
            )
        return tools_payload

    # ── tool execution ──────────────────────────────────────────────────

    @staticmethod
    def _enrich_error(server_name: str, body: str) -> str:
        text = body if body.startswith("[ERROR]") else f"[ERROR] {body}"
        lower = text.lower()
        if server_name == "vitaos" and (
            "connection" in lower or "unreachable" in lower or "refused" in lower
        ):
            if "open_target" not in lower:
                text += (
                    " (Sugerencia: abre 'obsidian' con open_target o usa "
                    "list_dir/read_text_file sobre ~/Documentos/VitaOS.)"
                )
        return text

    async def execute_tool(self, name: str, arguments: dict[str, Any]) -> ToolExecutionResult:
        """Invoke an MCP tool, emit ToolEvents on the EventBus, and never raise."""
        normalized_name = normalize_tool_name(name)
        server_name = self.server_for(normalized_name)
        if not self._connections:
            msg = "[ERROR] MCP session not initialised."
            await self._bus.publish(
                ToolEvent(tool=normalized_name, server=server_name, status="error", summary=msg)
            )
            return ToolExecutionResult(
                tool=normalized_name, server=server_name, output=msg, is_error=True
            )

        route = self._routes.get(normalized_name)
        if route is None:
            msg = f"[ERROR] Unknown tool: {normalized_name}"
            await self._bus.publish(
                ToolEvent(tool=normalized_name, server=server_name, status="error", summary=msg)
            )
            return ToolExecutionResult(
                tool=normalized_name, server=server_name, output=msg, is_error=True
            )

        conn, original_name = route
        server_name = conn.config.name
        await self._bus.publish(
            ToolEvent(
                tool=normalized_name,
                server=server_name,
                status="running",
                summary=_summarize_output(json.dumps(arguments, ensure_ascii=False)),
            )
        )
        try:
            result = await conn.session.call_tool(original_name, arguments)
            texts = [c.text for c in result.content if hasattr(c, "text")]
            body = "\n".join(texts) if texts else "(sin resultado)"
            is_err = bool(getattr(result, "is_error", False))
            if not is_err:
                try:
                    parsed = json.loads(body)
                    if isinstance(parsed, dict) and parsed.get("ok") is False:
                        is_err = True
                except ValueError:
                    pass
            if getattr(result, "is_error", False):
                out = self._enrich_error(server_name, body)
                await self._bus.publish(
                    ToolEvent(
                        tool=normalized_name,
                        server=server_name,
                        status="error",
                        summary=_summarize_output(out),
                    )
                )
                return ToolExecutionResult(
                    tool=normalized_name, server=server_name, output=out, is_error=True
                )
            await self._bus.publish(
                ToolEvent(
                    tool=normalized_name,
                    server=server_name,
                    status="error" if is_err else "ok",
                    summary=_summarize_output(body),
                )
            )
            return ToolExecutionResult(
                tool=normalized_name, server=server_name, output=body, is_error=is_err
            )
        except Exception as exc:  # noqa: BLE001
            out = self._enrich_error(
                server_name, f"[ERROR] Tool '{normalized_name}' failed: {exc}"
            )
            await self._bus.publish(
                ToolEvent(
                    tool=normalized_name,
                    server=server_name,
                    status="error",
                    summary=_summarize_output(out),
                )
            )
            return ToolExecutionResult(
                tool=normalized_name, server=server_name, output=out, is_error=True
            )

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        """Convenience wrapper returning just the tool output string."""
        res = await self.execute_tool(name, arguments)
        return res.output
