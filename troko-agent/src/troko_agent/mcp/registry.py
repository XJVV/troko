"""MCP client registry — discovers tools, compacts schemas, and emits ToolEvents."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import unicodedata
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from google.genai import types
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from pydantic import BaseModel, Field
from dotenv import dotenv_values

from troko_agent.core.events import EventBus, ToolEvent
from troko_agent.mcp.contracts import (
    CapabilityRegistry,
    requires_confirmation_for_call as contract_requires_confirmation,
    validate_and_normalize_arguments,
)
from troko_agent.security import (
    AuditEngine,
    ConfirmationEngine,
    ConfirmationError,
    PolicyDocument,
    PolicyEngine,
    SecurityConfig,
    ToolSecurityMetadata,
    redact_arguments,
    redact_text,
)
from troko_agent.operations import OperationState, SQLiteOperationJournal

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

_COMPACT_DESC_MAX_CHARS = 68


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
    security: ToolSecurityMetadata = Field(default_factory=ToolSecurityMetadata)


class ToolExecutionResult(BaseModel):
    """Structured outcome of invoking an MCP tool."""

    tool: str
    server: str
    output: str
    is_error: bool = False
    outcome_uncertain: bool = False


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

        catalog_path = settings.mcp_tool_catalog_file
        if catalog_path.is_absolute():
            self._catalog_path = catalog_path
        else:
            base = Path(os.path.abspath(settings.mcp_servers_file)).parent
            self._catalog_path = base / catalog_path

        enabled_servers = {server.name: server for server in self._servers if server.enabled}
        self._server_configs: dict[str, MCPServerConfig] = enabled_servers
        self._catalog_servers: dict[str, dict[str, Any]] = {}

        self._connections: dict[str, _Connection] = {}
        self._routes: dict[str, tuple[str, str]] = {}
        self._specs: dict[str, ToolSpec] = {}
        self._confirm: set[str] = set()
        self._locks: dict[str, asyncio.Lock] = {name: asyncio.Lock() for name in enabled_servers}
        self.failed_servers: dict[str, str] = {}

        # Local policy is authoritative; MCP annotations/catalog metadata cannot grant access.
        project_root = Path(__file__).resolve().parents[3]
        configured_base = Path(os.path.abspath(settings.mcp_servers_file)).parent
        config_base = configured_base if (configured_base / "security.json").is_file() else project_root
        self._security_config = SecurityConfig.load(config_base / "security.json", local_path=config_base / "security.local.json")
        self._policy = PolicyEngine(PolicyDocument.load(config_base / "policies.json"))
        self._operation_journal = SQLiteOperationJournal(settings.agent_db_path)
        self._audit = AuditEngine(settings.agent_db_path)
        self._confirmation_engine = ConfirmationEngine(ttl_seconds=300.0)
        self._operation_grants: dict[str, str] = {}
        self._capabilities = CapabilityRegistry(self)
        env_file = configured_base / ".env"
        self._dotenv_values = dotenv_values(env_file) if env_file.is_file() else {}

    @property
    def capabilities(self) -> CapabilityRegistry:
        return self._capabilities

    @property
    def specs(self) -> dict[str, ToolSpec]:
        return dict(self._specs)

    @property
    def server_tool_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for spec in self._specs.values():
            counts[spec.server_name] = counts.get(spec.server_name, 0) + 1
        return counts

    @staticmethod
    def _search_tokens(value: str) -> set[str]:
        """Normalize text and split words, including snake_case identifiers."""
        norm = unicodedata.normalize("NFKD", value.casefold())
        plain = "".join(c for c in norm if not unicodedata.combining(c))
        return set(re.findall(r"[a-z0-9]+", plain))

    def is_authorized(self, name: str) -> bool:
        """Return whether local policy currently authorizes this tool and its permissions."""
        spec = self._specs.get(normalize_tool_name(name))
        if spec is None:
            return False
        decision = self._policy.authorize(
            spec.server_name, spec.original_name, spec.security,
            granted_permissions=self._security_config.granted_permissions,
        )
        return decision.allowed

    def validate_call_arguments(self, name: str, arguments: Any) -> tuple[dict[str, Any], str | None]:
        """Validate and normalize arguments against the centralized ToolSpec contract."""
        normalized_name = normalize_tool_name(name)
        spec = self._specs.get(normalized_name)
        if spec is None:
            return (dict(arguments) if isinstance(arguments, dict) else {}), (
                f"Herramienta desconocida: {normalized_name}."
            )
        return validate_and_normalize_arguments(spec, arguments)

    def requires_confirmation_for_call(self, name: str, arguments: dict[str, Any]) -> bool:
        """True if tool metadata or specific action arguments (e.g. close_window) require approval."""
        normalized_name = normalize_tool_name(name)
        spec = self._specs.get(normalized_name)
        if spec is None:
            return normalized_name in self._confirm
        return contract_requires_confirmation(spec, arguments)

    def stage_operation(self, name: str, arguments: dict[str, Any]) -> str | None:
        """Persist a high-risk operation before asking the user to approve it."""
        normalized = normalize_tool_name(name)
        route = self._routes.get(normalized)
        spec = self._specs.get(normalized)
        if route is None or spec is None or not self.is_authorized(normalized):
            return None
        normalized_args, err = validate_and_normalize_arguments(spec, arguments)
        if err is not None or not contract_requires_confirmation(spec, normalized_args):
            if err is not None:
                self.audit_event(
                    "operation_invalid_arguments",
                    details={"tool": normalized, "error": err, "arguments": arguments},
                )
            return None
        server_name, _ = route
        safe_arguments = redact_arguments(normalized_args, spec.security.sensitivity)
        operation = self._operation_journal.create(
            server=server_name,
            tool=spec.original_name,
            arguments=normalized_args,
            stored_arguments=safe_arguments,
        )
        self._operation_journal.transition(operation.operation_id, OperationState.AUTHORIZED)
        self._operation_journal.transition(operation.operation_id, OperationState.PENDING_CONFIRMATION)
        grant = self._confirmation_engine.issue(operation.operation_id, normalized_args)
        self._operation_grants[operation.operation_id] = grant.confirmation_id
        self._audit.record(
            "confirmation_staged",
            operation_id=operation.operation_id,
            details={"server": server_name, "tool": spec.original_name, "arguments": safe_arguments},
        )
        return operation.operation_id

    def attach_confirmation(self, operation_id: str, confirmation_id: str) -> None:
        self._operation_journal.set_confirmation_id(operation_id, confirmation_id)

    def cancel_operation(self, operation_id: str, *, reason: str = "cancelled") -> bool:
        self._operation_grants.pop(operation_id, None)
        self._confirmation_engine.invalidate_operation(operation_id)
        try:
            operation = self._operation_journal.get(operation_id)
            if operation.state != OperationState.PENDING_CONFIRMATION:
                return False
            self._operation_journal.transition(operation_id, OperationState.CANCELLED, error=reason)
            self._audit.record("operation_cancelled", operation_id=operation_id, details={"reason": reason})
            return True
        except Exception:
            logger.warning("Could not cancel staged operation %s", operation_id, exc_info=True)
            return False

    def search_tools(self, query: str, *, limit: int = 6) -> list[ToolSpec]:
        """Find authorized tools using Spanish-English capability matching."""
        return self._capabilities.search(query, limit=limit)

    def tool_view(self, names: set[str] | list[str] | tuple[str, ...], *, include_discovery: bool = True) -> "ToolRegistryView":
        allowed = {normalize_tool_name(name) for name in names}
        allowed.intersection_update(self._specs)
        allowed = {name for name in allowed if self.is_authorized(name)}
        return ToolRegistryView(self, allowed, include_discovery=include_discovery)

    # ── lifecycle ───────────────────────────────────────────────────────

    async def connect(self) -> list[types.Tool]:
        """Load and validate static catalog specs without starting MCP servers."""
        self._operation_grants.clear()
        self._confirmation_engine = ConfirmationEngine(ttl_seconds=300.0)
        recovered = self._operation_journal.recover_after_restart()
        for operation in recovered:
            self._audit.record("operation_recovered", operation_id=operation.operation_id,
                               details={"state": operation.state.value, "error": operation.error})
        if self._connections:
            await self.close()

        self._routes.clear()
        self._specs.clear()
        self._confirm.clear()
        self._catalog_servers.clear()
        self.failed_servers = {}

        if not self._catalog_path.is_file():
            raise RuntimeError(f"No existe el catálogo MCP requerido: {self._catalog_path}")

        self._catalog_servers = self._load_catalog()
        self._register_catalog()
        return self.to_google_tools()

    async def _ensure_connected(self, server_name: str) -> _Connection:
        """Connect lazily to one server and reuse its session."""
        conn = self._connections.get(server_name)
        if conn is not None:
            return conn

        lock = self._locks[server_name]
        async with lock:
            # Another coroutine may have connected while we waited.
            conn = self._connections.get(server_name)
            if conn is not None:
                return conn

            cfg = self._server_configs[server_name]
            conn = await self._open(cfg)
            try:
                self._validate_live_tools(conn, self._catalog_servers[server_name])
            except BaseException:
                await conn.stack.aclose()
                raise

            self._connections[server_name] = conn
            self.failed_servers.pop(server_name, None)
            return conn

    async def _open(self, cfg: MCPServerConfig) -> _Connection:
        """Start one server subprocess and initialise its MCP session."""
        # MCP subprocesses receive a deliberately small environment. In particular,
        # provider/API credentials from the Agent process are never inherited wholesale.
        env: dict[str, str] = {}
        for key in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT"):
            value = os.environ.get(key)
            if value:
                env[key] = value
        env["PYTHONUNBUFFERED"] = "1"
        for variable in cfg.env_allowlist:
            value = os.environ.get(variable)
            if value is not None:
                env[variable] = value
        if cfg.src is not None:
            env["PYTHONPATH"] = os.path.abspath(cfg.src)
        for key, configured in cfg.env.items():
            if configured.startswith("${") and configured.endswith("}"):
                variable = configured[2:-1]
                optional = variable.endswith("?")
                variable = variable[:-1] if optional else variable
                if not variable or not variable.replace("_", "").isalnum():
                    raise RuntimeError(f"Referencia de entorno inválida para {cfg.name}.{key}")
                value = os.environ.get(variable)
                if value is None:
                    value = self._dotenv_values.get(variable)
                if value is None and not optional:
                    raise RuntimeError(f"Falta la variable de entorno requerida {variable} para {cfg.name}")
                if value is not None:
                    env[key] = value
            else:
                env[key] = configured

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
                requires_confirmation=(destructive or bool((self._security_config.for_tool(conn.config.name, original) or ToolSecurityMetadata()).requires_confirmation)),
                security=(self._security_config.for_tool(conn.config.name, original) or ToolSecurityMetadata()),
            )
            self._routes[exposed] = (conn.config.name, original)
            self._specs[exposed] = spec
            if spec.requires_confirmation:
                self._confirm.add(exposed)
            registered.append(spec)
        return registered

    def _load_catalog(self) -> dict[str, dict[str, Any]]:
        """Load and validate the static MCP tool catalog."""
        try:
            raw = json.loads(self._catalog_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f"No se pudo cargar el catálogo MCP {self._catalog_path}: {exc}"
            ) from exc

        if not isinstance(raw, dict) or raw.get("version") != 1:
            raise RuntimeError("Versión de catálogo MCP no soportada.")
        servers = raw.get("servers")
        if not isinstance(servers, list):
            raise RuntimeError("El catálogo MCP no contiene una lista de servidores.")

        catalog: dict[str, dict[str, Any]] = {}
        for server in servers:
            if not isinstance(server, dict):
                raise RuntimeError("Entrada de servidor inválida en catálogo MCP.")
            name, module, tools = server.get("name"), server.get("module"), server.get("tools")
            if not isinstance(name, str) or not name:
                raise RuntimeError("Servidor sin nombre en catálogo MCP.")
            if name in catalog:
                raise RuntimeError(f"Servidor duplicado en catálogo MCP: {name}")
            if not isinstance(module, str) or not module:
                raise RuntimeError(f"Módulo inválido para servidor {name}.")
            if not isinstance(tools, list):
                raise RuntimeError(f"Lista de herramientas inválida para {name}.")

            seen_tools: set[str] = set()
            for tool in tools:
                if not isinstance(tool, dict):
                    raise RuntimeError(f"Herramienta inválida en servidor {name}.")
                tool_name, schema = tool.get("name"), tool.get("input_schema")
                description, destructive = tool.get("description"), tool.get("destructive_hint")
                if not isinstance(tool_name, str) or not tool_name:
                    raise RuntimeError(f"Herramienta sin nombre en {name}.")
                if tool_name in seen_tools:
                    raise RuntimeError(f"Herramienta duplicada en {name}: {tool_name}")
                if not isinstance(schema, dict):
                    raise RuntimeError(f"Schema inválido para {name}.{tool_name}")
                if not isinstance(description, str):
                    raise RuntimeError(f"Descripción inválida para {name}.{tool_name}")
                if not isinstance(destructive, bool):
                    raise RuntimeError(f"destructive_hint inválido para {name}.{tool_name}")
                seen_tools.add(tool_name)
            catalog[name] = server

        enabled_names = set(self._server_configs.keys())
        unexpected = catalog.keys() - enabled_names
        if unexpected:
            raise RuntimeError(
                "El catálogo contiene servidores no habilitados o no configurados: "
                + ", ".join(sorted(unexpected))
            )
        missing = enabled_names - catalog.keys()
        if missing:
            raise RuntimeError(
                "Faltan servidores habilitados en el catálogo MCP: " + ", ".join(sorted(missing))
            )
        return catalog

    def _register_catalog(self) -> list[ToolSpec]:
        """Atomically register tool specs from the validated static catalog."""
        routes: dict[str, tuple[str, str]] = {}
        specs: dict[str, ToolSpec] = {}
        confirm: set[str] = set()
        registered: list[ToolSpec] = []

        for server_name in self._server_configs:
            catalog_server = self._catalog_servers[server_name]

            for tool in catalog_server["tools"]:
                original = tool["name"]
                exposed = (
                    f"{server_name}__{original}"
                    if original in routes
                    else original
                )

                if exposed in routes:
                    raise RuntimeError(
                        f"Colisión de nombre de herramienta: {exposed}"
                    )

                spec = ToolSpec(
                    exposed_name=exposed,
                    original_name=original,
                    server_name=server_name,
                    description=tool["description"].strip(),
                    parameters_schema=self._normalize_object_schema(
                        tool["input_schema"]
                    ),
                    requires_confirmation=(tool["destructive_hint"] or bool((self._security_config.for_tool(server_name, original) or ToolSecurityMetadata()).requires_confirmation)),
                    security=(self._security_config.for_tool(server_name, original) or ToolSecurityMetadata()),
                )

                routes[exposed] = (server_name, original)
                specs[exposed] = spec

                if spec.requires_confirmation:
                    confirm.add(exposed)

                registered.append(spec)

        # Publicar el registro únicamente cuando todas las herramientas
        # hayan sido validadas y construidas sin colisiones.
        self._routes = routes
        self._specs = specs
        self._confirm = confirm

        return registered

    def _validate_live_tools(self, conn: _Connection, catalog_server: dict[str, Any]) -> None:
        """Atomically verify that a live server's metadata matches the static catalog."""
        cfg = conn.config
        if catalog_server["module"] != cfg.module:
            raise RuntimeError(f"El módulo de {cfg.name} no coincide con el catálogo.")
        live_tools: dict[str, Any] = {}
        for tool in conn.tools:
            name = getattr(tool, "name", None)
            if not name:
                raise RuntimeError(f"{cfg.name} publicó una herramienta sin nombre.")
            if name in live_tools:
                raise RuntimeError(f"{cfg.name} publicó la herramienta duplicada {name}.")
            live_tools[name] = tool
        catalog_tools = {tool["name"]: tool for tool in catalog_server["tools"]}
        if live_tools.keys() != catalog_tools.keys():
            missing = catalog_tools.keys() - live_tools.keys()
            unexpected = live_tools.keys() - catalog_tools.keys()
            raise RuntimeError(
                f"Las herramientas de {cfg.name} no coinciden con el catálogo. "
                f"Faltantes: {sorted(missing)}. Inesperadas: {sorted(unexpected)}. Regenera tool_catalog.json."
            )
        for original, live_tool in live_tools.items():
            cat = catalog_tools[original]
            desc = getattr(live_tool, "description", None) or ""
            schema = getattr(live_tool, "input_schema", None)
            if schema is None:
                schema = getattr(live_tool, "inputSchema", None)
            if schema is None:
                schema = {"type": "object", "properties": {}}
            if desc != cat["description"]:
                raise RuntimeError(f"La descripción de {cfg.name}.{original} no coincide con el catálogo.")
            if schema != cat["input_schema"]:
                raise RuntimeError(f"El schema de {cfg.name}.{original} no coincide con el catálogo.")
            if _is_destructive(live_tool) != cat["destructive_hint"]:
                raise RuntimeError(f"El destructiveHint de {cfg.name}.{original} no coincide con el catálogo.")

    def _event_summary(self, name: str, output: str) -> str:
        spec = self._specs.get(normalize_tool_name(name))
        if spec and spec.security.sensitivity.value != "public":
            return "[ERROR] detalles omitidos por política de sensibilidad" if output.startswith("[ERROR]") else "[contenido omitido por política de sensibilidad]"
        return _summarize_output(redact_text(output))

    def redact_tool_arguments(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        spec = self._specs.get(normalize_tool_name(name))
        sensitivity = spec.security.sensitivity if spec else "personal"
        return redact_arguments(arguments, sensitivity)

    def audit_event(self, event: str, *, details: dict[str, Any] | None = None) -> str:
        """Write a redacted Agent-level security event to the durable audit trail."""
        safe_details = dict(details or {})
        tool_name = safe_details.get("tool")
        if isinstance(tool_name, str):
            spec = self._specs.get(normalize_tool_name(tool_name))
            if spec and "arguments" in safe_details:
                safe_details["arguments"] = redact_arguments(safe_details["arguments"], spec.security.sensitivity)
        calls = safe_details.get("calls")
        if isinstance(calls, list):
            for call in calls:
                if isinstance(call, dict) and isinstance(call.get("tool"), str):
                    spec = self._specs.get(normalize_tool_name(call["tool"]))
                    if spec and "arguments" in call:
                        call["arguments"] = redact_arguments(call["arguments"], spec.security.sensitivity)
        return self._audit.record(event, details=safe_details)

    def requires_confirmation(self, name: str) -> bool:
        return normalize_tool_name(name) in self._confirm

    def server_for(self, name: str) -> str:
        spec = self._specs.get(normalize_tool_name(name))
        return spec.server_name if spec else "unknown"

    async def close(self) -> None:
        """Close active MCP sessions without clearing the static registry."""
        connections = list(self._connections.values())[::-1]
        self._connections.clear()

        for conn in connections:
            try:
                await conn.stack.aclose()
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Error closing MCP server %r: %s",
                    conn.config.name,
                    exc,
                )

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

    def to_google_tools(self, *, names: set[str] | None = None, include_discovery: bool = False) -> list[types.Tool]:
        selected = [s for n, s in self._specs.items()
                    if (names is None or n in names) and self.is_authorized(n)]
        if not selected and not include_discovery:
            return []
        declarations = [
            types.FunctionDeclaration(
                name=s.exposed_name,
                description=s.description or s.exposed_name,
                parameters=self._schema_to_gemini(s.parameters_schema) if s.parameters_schema else None,
            )
            for s in selected
        ]
        if include_discovery:
            declarations.append(types.FunctionDeclaration(
                name="discover_tools",
                description="Busca herramientas adicionales disponibles para una tarea. Úsala si falta una capacidad.",
                parameters=self._schema_to_gemini({"type": "object", "properties": {"query": {"type": "string", "description": "Capacidad o tarea."}}, "required": ["query"]}),
            ))
        return [types.Tool(function_declarations=declarations)]

    def _schema_to_openai(self, node: dict[str, Any], *, compact: bool) -> dict[str, Any]:
        json_type = str(node.get("type", "string")).lower()
        out: dict[str, Any] = {
            "type": [json_type, "null"] if node.get("nullable") else json_type
        }
        if not compact and node.get("description"):
            out["description"] = node["description"]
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


    def to_openai_tools(
        self,
        *,
        compact: bool = True,
        names: set[str] | None = None,
        include_discovery: bool = False,
    ) -> list[dict[str, Any]]:
        """Build OpenAI/Groq tool payloads, compacting schemas to save TPM tokens."""
        tools_payload: list[dict[str, Any]] = []

        selected = [
            spec
            for name, spec in self._specs.items()
            if (names is None or name in names) and self.is_authorized(name)
        ]

        for spec in selected:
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

            tools_payload.append({
                "type": "function",
                "function": {
                    "name": spec.exposed_name,
                    "description": desc,
                    "parameters": params,
                },
            })

        if include_discovery:
            discovery_schema = {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Describe la capacidad o tarea que necesitas.",
                    }
                },
                "required": ["query"],
            }

            tools_payload.append({
                "type": "function",
                "function": {
                    "name": "discover_tools",
                    "description": (
                        "Busca herramientas adicionales disponibles. "
                        "Úsala si falta una capacidad entre las herramientas actuales."
                    ),
                    "parameters": self._schema_to_openai(
                        discovery_schema,
                        compact=compact,
                    ),
                },
            })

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

    @staticmethod
    def _outcome_uncertain(result: ToolExecutionResult) -> bool:
        if result.outcome_uncertain:
            return True
        try:
            payload = json.loads(result.output)
        except (TypeError, ValueError):
            return False
        if not isinstance(payload, dict):
            return False
        return bool(payload.get("outcome_uncertain")) or payload.get("error_code") == "outcome_uncertain"

    async def execute_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        confirmed: bool = False,
        operation_id: str | None = None,
        confirmation_id: str | None = None,
        cleanup: bool = False,
    ) -> ToolExecutionResult:
        """Authorize, journal, then invoke an MCP tool; default policy is deny."""
        normalized_name = normalize_tool_name(name)
        route = self._routes.get(normalized_name)
        spec = self._specs.get(normalized_name)
        if route is None and spec is None:
            return ToolExecutionResult(
                tool=normalized_name,
                server="",
                output="[ERROR] Herramienta no registrada. Ejecución denegada.",
                is_error=True,
            )
        if route is None or spec is None:
            return ToolExecutionResult(tool=normalized_name, server="", output="[ERROR] La ruta de la herramienta no tiene metadata de seguridad.", is_error=True)
        server_name, _ = route
        normalized_args, contract_err = validate_and_normalize_arguments(spec, arguments)
        if contract_err is not None:
            if operation_id:
                self.cancel_operation(operation_id, reason="invalid_arguments")
            self.audit_event(
                "operation_invalid_arguments",
                details={"tool": normalized_name, "error": contract_err, "arguments": arguments},
            )
            message = f"[ERROR] {contract_err}"
            await self._bus.publish(
                ToolEvent(tool=normalized_name, server=server_name, status="error", summary=message)
            )
            return ToolExecutionResult(
                tool=normalized_name, server=server_name, output=message, is_error=True
            )

        needs_confirm = contract_requires_confirmation(spec, normalized_args)
        if needs_confirm and not confirmed:
            self.audit_event(
                "confirmation_required",
                details={"tool": normalized_name, "arguments": normalized_args},
            )
            message = "[ERROR] Esta operación requiere confirmación explícita del usuario."
            await self._bus.publish(
                ToolEvent(tool=normalized_name, server=server_name, status="error", summary=message)
            )
            return ToolExecutionResult(
                tool=normalized_name, server=server_name, output=message, is_error=True
            )
        if needs_confirm and confirmed and not operation_id and not (cleanup and spec.security.cleanup_only):
            message = "[ERROR] La confirmación no está vinculada a una operación pendiente."
            return ToolExecutionResult(
                tool=normalized_name, server=server_name, output=message, is_error=True
            )
        if cleanup and not spec.security.cleanup_only:
            message = "[ERROR] Esta herramienta no está autorizada como limpieza de una operación pendiente."
            return ToolExecutionResult(
                tool=normalized_name, server=server_name, output=message, is_error=True
            )
        decision = self._policy.authorize(
            server_name,
            spec.original_name,
            spec.security,
            granted_permissions=self._security_config.granted_permissions,
        )
        if not decision.allowed:
            if operation_id:
                try:
                    self._operation_journal.transition(
                        operation_id, OperationState.FAILED, error=decision.reason
                    )
                except Exception:
                    pass
                self._operation_grants.pop(operation_id, None)
                self._confirmation_engine.invalidate_operation(operation_id)
            message = f"[ERROR] Operación denegada por política local: {decision.reason}."
            self._audit.record(
                "operation_denied",
                operation_id=operation_id,
                details={
                    "server": server_name,
                    "tool": spec.original_name,
                    "reason": decision.reason,
                    "policy": decision.matched_policy,
                },
            )
            await self._bus.publish(
                ToolEvent(tool=normalized_name, server=server_name, status="error", summary=message)
            )
            return ToolExecutionResult(
                tool=normalized_name, server=server_name, output=message, is_error=True
            )

        safe_arguments = redact_arguments(normalized_args, spec.security.sensitivity)
        if operation_id:
            operation = self._operation_journal.get(operation_id)
            if (
                operation.server != server_name
                or operation.tool != spec.original_name
                or operation.arguments_hash != ConfirmationEngine.digest(normalized_args)
                or operation.state != OperationState.PENDING_CONFIRMATION
                or not confirmation_id
                or operation.confirmation_id != confirmation_id
            ):
                message = "[ERROR] La confirmación no coincide con la operación pendiente."
                self.cancel_operation(operation_id, reason="confirmation_mismatch")
                return ToolExecutionResult(
                    tool=normalized_name, server=server_name, output=message, is_error=True
                )
            grant_id = self._operation_grants.pop(operation_id, None)
            if grant_id is not None:
                try:
                    self._confirmation_engine.consume(grant_id, operation_id, normalized_args)
                except ConfirmationError as exc:
                    message = f"[ERROR] La confirmación expiró o ya no es válida: {exc}."
                    self.cancel_operation(operation_id, reason="confirmation_grant_invalid")
                    return ToolExecutionResult(
                        tool=normalized_name, server=server_name, output=message, is_error=True
                    )
            self._operation_journal.transition(operation_id, OperationState.READY)
            operation_ref = operation_id
        else:
            operation = self._operation_journal.create(
                server=server_name,
                tool=spec.original_name,
                arguments=normalized_args,
                stored_arguments=safe_arguments,
            )
            operation_ref = operation.operation_id
            self._audit.record(
                "operation_created",
                operation_id=operation_ref,
                details={
                    "server": server_name,
                    "tool": spec.original_name,
                    "arguments": safe_arguments,
                },
            )
            self._operation_journal.transition(operation_ref, OperationState.AUTHORIZED)
            self._operation_journal.transition(operation_ref, OperationState.READY)
        self._operation_journal.transition(operation_ref, OperationState.RUNNING)
        self._audit.record("operation_started", operation_id=operation_ref)
        dispatch_arguments = dict(normalized_args)
        properties = (spec.parameters_schema or {}).get("properties", {})
        if (confirmed or cleanup) and "confirmed" in properties:
            dispatch_arguments["confirmed"] = True
        try:
            result = await self._execute_tool_unjournaled(normalized_name, dispatch_arguments)
            target = (
                OperationState.UNCERTAIN if self._outcome_uncertain(result)
                else OperationState.FAILED if result.is_error
                else OperationState.SUCCEEDED
            )
            stored_output = result.output[:4000] if spec.security.sensitivity.value == "public" else "[REDACTED]"
            self._operation_journal.transition(operation_ref, target, result={"is_error": result.is_error, "output": stored_output})
            self._audit.record("operation_finished", operation_id=operation_ref,
                               details={"state": target.value, "is_error": result.is_error})
            return result
        except BaseException as exc:
            target = OperationState.UNCERTAIN if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)) else OperationState.FAILED
            self._operation_journal.transition(operation_ref, target, error=type(exc).__name__)
            self._audit.record("operation_interrupted", operation_id=operation_ref,
                               details={"state": target.value, "error_type": type(exc).__name__})
            raise

    async def _execute_tool_unjournaled(
        self,
        name: str,
        arguments: dict[str, Any],
    ) -> ToolExecutionResult:
        """Invoke an MCP tool, connecting its server only when needed."""
        normalized_name = normalize_tool_name(name)
        route = self._routes.get(normalized_name)

        if route is None:
            msg = f"[ERROR] Unknown tool: {normalized_name}"
            await self._bus.publish(
                ToolEvent(tool=normalized_name, server="unknown", status="error", summary=msg)
            )
            return ToolExecutionResult(
                tool=normalized_name, server="unknown", output=msg, is_error=True
            )

        server_name, original_name = route
        spec = self._specs.get(normalized_name)
        await self._bus.publish(
            ToolEvent(
                tool=normalized_name,
                server=server_name,
                status="running",
                summary=_summarize_output(json.dumps(self.redact_tool_arguments(normalized_name, arguments), ensure_ascii=False)),
            )
        )

        try:
            conn = await self._ensure_connected(server_name)
        except Exception as exc:  # noqa: BLE001
            self.failed_servers[server_name] = (
                f"{type(exc).__name__}: {exc}"
            )
            out = self._enrich_error(
                server_name,
                f"[ERROR] No se pudo conectar con '{server_name}': {exc}",
            )
            await self._bus.publish(
                ToolEvent(
                    tool=normalized_name,
                    server=server_name,
                    status="error",
                    summary=self._event_summary(normalized_name, out),
                )
            )
            return ToolExecutionResult(
                tool=normalized_name,
                server=server_name,
                output=out,
                is_error=True,
            )

        try:
            timeout_seconds = spec.security.timeout_seconds if spec else 30.0
            result = await asyncio.wait_for(
                conn.session.call_tool(original_name, arguments),
                timeout=timeout_seconds,
            )

            texts = [
                content.text
                for content in result.content
                if hasattr(content, "text")
            ]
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
                        summary=self._event_summary(normalized_name, out),
                    )
                )
                return ToolExecutionResult(
                    tool=normalized_name,
                    server=server_name,
                    output=out,
                    is_error=True,
                )

            await self._bus.publish(
                ToolEvent(
                    tool=normalized_name,
                    server=server_name,
                    status="error" if is_err else "ok",
                    summary=self._event_summary(normalized_name, body),
                )
            )
            return ToolExecutionResult(
                tool=normalized_name,
                server=server_name,
                output=body,
                is_error=is_err,
            )

        except Exception as exc:  # noqa: BLE001
            # Evict dead stdio connections on transport failures so subsequent calls reconnect cleanly.
            if isinstance(
                exc, (BrokenPipeError, EOFError, ConnectionResetError)
            ) or type(exc).__name__ in {
                "ClosedResourceError",
                "BrokenResourceError",
                "ClosedMemoryObjectSendStream",
                "EndOfStream",
            }:
                dead = self._connections.pop(server_name, None)
                if dead is not None:
                    try:
                        await dead.stack.aclose()
                    except Exception:  # noqa: BLE001
                        pass
            out = self._enrich_error(
                server_name,
                f"[ERROR] Tool '{normalized_name}' failed: {exc}",
            )
            await self._bus.publish(
                ToolEvent(
                    tool=normalized_name,
                    server=server_name,
                    status="error",
                    summary=self._event_summary(normalized_name, out),
                )
            )
            return ToolExecutionResult(
                tool=normalized_name,
                server=server_name,
                output=out,
                is_error=True,
                outcome_uncertain=True,
            )

    async def call_tool(self, name: str, arguments: dict[str, Any], *, confirmed: bool = False,
                        operation_id: str | None = None, confirmation_id: str | None = None,
                        cleanup: bool = False) -> str:
        """Convenience wrapper returning just the tool output string."""
        res = await self.execute_tool(name, arguments, confirmed=confirmed,
                                      operation_id=operation_id, confirmation_id=confirmation_id, cleanup=cleanup)
        return res.output

    async def call_tool_confirmed(self, name: str, arguments: dict[str, Any], *,
                                  operation_id: str | None = None, confirmation_id: str | None = None,
                                  cleanup: bool = False) -> str:
        """Execute a call already approved by the Agent confirmation state machine."""
        return await self.call_tool(name, arguments, confirmed=True,
                                    operation_id=operation_id, confirmation_id=confirmation_id, cleanup=cleanup)


class ToolRegistryView:
    def __init__(self, registry: ToolRegistry, names: set[str], *, include_discovery: bool = True) -> None:
        self._registry, self._names, self._include_discovery = registry, frozenset(names), include_discovery

    @property
    def exposed_names(self) -> frozenset[str]:
        if self._include_discovery:
            return self._names | {"discover_tools"}
        return self._names

    def contains(self, name: str) -> bool:
        return normalize_tool_name(name) in self.exposed_names

    def to_google_tools(self) -> list[types.Tool]:
        return self._registry.to_google_tools(names=set(self._names), include_discovery=self._include_discovery)

    def to_openai_tools(self, *, compact: bool = True) -> list[dict[str, Any]]:
        return self._registry.to_openai_tools(compact=compact, names=set(self._names), include_discovery=self._include_discovery)
