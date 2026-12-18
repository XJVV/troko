"""Centralized MCP tool capability registry, contract adapters, and schema validation."""

from __future__ import annotations

import re
import unicodedata
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from troko_agent.mcp.registry import ToolSpec

_SPANISH_SYNONYMS: dict[str, set[str]] = {
    # Files, folders & organization
    "archivo": {"file", "files", "find", "list", "read", "move", "dir", "academic"},
    "archivos": {"file", "files", "find", "list", "read", "move", "dir", "academic"},
    "fichero": {"file", "files", "find", "read", "move"},
    "documento": {"file", "files", "read", "find", "move", "academic", "migration"},
    "documentos": {"file", "files", "list", "dir", "find", "read", "move", "academic", "migration"},
    "descarga": {"list", "dir", "find", "organize", "academic", "migration"},
    "descargas": {"list", "dir", "find", "organize", "academic", "migration"},
    "carpeta": {"dir", "directory", "list", "create", "find", "folder", "move"},
    "carpetas": {"dir", "directory", "list", "create", "find", "folder"},
    "directorio": {"dir", "directory", "list", "create"},
    "directorios": {"dir", "directory", "list", "create"},
    "subcarpeta": {"dir", "list", "depth", "create"},
    "subcarpetas": {"dir", "list", "depth", "create"},
    "ruta": {"find", "list", "dir", "move", "read"},
    "pdf": {"find", "file", "files", "academic", "migration", "organize"},
    "docx": {"find", "file", "files", "academic", "migration"},
    "pptx": {"find", "file", "files", "academic", "migration"},
    "python": {"find", "file", "files", "academic", "migration", "read"},
    "buscar": {"search", "find", "knowledge", "browser"},
    "busca": {"search", "find", "knowledge", "browser"},
    "encuentra": {"find", "search"},
    "encontrar": {"find", "search"},
    "revisar": {"list", "dir", "read", "vault", "find", "academic"},
    "revisa": {"list", "dir", "read", "vault", "find", "academic"},
    "listar": {"list", "dir", "vault", "projects", "study", "records", "windows"},
    "lista": {"list", "dir", "vault", "projects", "study", "records", "windows"},
    "ver": {"list", "read", "get", "status"},
    "muestra": {"list", "read", "get", "status"},
    "mostrar": {"list", "read", "get", "status"},
    "inspeccionar": {"list", "dir", "read", "vault"},
    "inspecciona": {"list", "dir", "read", "vault"},
    "leer": {"read", "note", "text", "file", "page"},
    "lee": {"read", "note", "text", "file", "page"},
    "contenido": {"read", "note", "text", "page"},
    "texto": {"read", "text", "file", "whatsapp"},
    "crear": {"create", "directory", "capture", "inbox", "calendar", "event", "report"},
    "crea": {"create", "directory", "capture", "inbox", "calendar", "event", "report"},
    "mover": {"move", "file", "migrate", "migration", "academic", "organize"},
    "mueve": {"move", "file", "migrate", "migration", "academic"},
    "migrar": {"academic", "migration", "propose", "apply", "move"},
    "migra": {"academic", "migration", "propose", "apply", "move"},
    "migracion": {"academic", "migration", "propose", "apply", "update"},
    "clasificar": {"academic", "migration", "propose", "update"},
    "clasifica": {"academic", "migration", "propose", "update"},
    "organizar": {"organize", "propose", "apply", "academic", "migration", "move"},
    "organiza": {"organize", "propose", "apply", "academic", "migration", "move"},
    "ordenar": {"organize", "propose", "apply", "academic", "migration"},
    "ordena": {"organize", "propose", "apply", "academic", "migration"},
    "renombrar": {"move", "file"},
    "renombra": {"move", "file"},
    "borrar": {"trash", "delete", "discard"},
    "borra": {"trash", "delete", "discard"},
    "eliminar": {"trash", "delete", "discard"},
    "elimina": {"trash", "delete", "discard"},
    "papelera": {"trash", "file"},
    "deshacer": {"undo", "file", "organize", "academic"},
    "deshaz": {"undo", "file", "organize", "academic"},
    "revertir": {"undo"},
    # VitaOS, study, projects, tasks & reports
    "vitaos": {"vitaos", "vault", "note", "list", "read", "study", "project", "inbox", "academic"},
    "obsidian": {"vitaos", "vault", "note", "open"},
    "boveda": {"vault", "list", "read", "search"},
    "nota": {"note", "read", "capture", "inbox", "search"},
    "notas": {"note", "vault", "list", "read", "search"},
    "inbox": {"inbox", "capture", "report"},
    "informe": {"report", "inbox", "create", "academic"},
    "reporte": {"report", "inbox", "create", "academic"},
    "academico": {"academic", "migration", "propose", "apply", "study"},
    "academicos": {"academic", "migration", "propose", "apply", "study"},
    "materia": {"study", "record", "academic"},
    "curso": {"study", "academic", "migration"},
    "cursos": {"study", "academic", "migration"},
    "tarea": {"task", "tasks", "today"},
    "tareas": {"task", "tasks", "today"},
    "pendiente": {"task", "tasks", "today"},
    "pendientes": {"task", "tasks", "today"},
    "proyecto": {"project", "projects", "status"},
    "proyectos": {"project", "projects", "list", "status"},
    "guardar": {"save", "store", "write", "capture"},
    "guarda": {"save", "store", "write", "capture"},
    "anotar": {"capture", "inbox"},
    "anota": {"capture", "inbox"},
    "registro": {"record", "records", "study", "save", "list"},
    "registros": {"record", "records", "study", "list"},
    "estudio": {"study", "session", "record", "records"},
    "estudiar": {"study", "session"},
    "sesion": {"session", "study", "browser"},
    "sesiones": {"sessions", "study"},
    "confirmar": {"confirm", "apply", "approve"},
    "confirma": {"confirm", "apply", "approve"},
    "descartar": {"discard", "delete"},
    "descarta": {"discard", "delete"},
    # Desktop, media, system & windows
    "abrir": {"open", "target", "browser"},
    "abre": {"open", "target", "browser"},
    "aplicacion": {"open", "target"},
    "app": {"open", "target"},
    "enlace": {"open", "target", "browser"},
    "spotify": {"open", "target", "media"},
    "musica": {"media", "control", "play", "pause", "next"},
    "cancion": {"media", "control", "next", "previous", "playing"},
    "reproducir": {"media", "play"},
    "reproduce": {"media", "play"},
    "pausa": {"media", "pause"},
    "pausar": {"media", "pause"},
    "volumen": {"system", "volume"},
    "sube": {"system", "volume", "brightness"},
    "baja": {"system", "volume", "brightness"},
    "silencio": {"system", "mute"},
    "silenciar": {"system", "mute"},
    "brillo": {"system", "brightness"},
    "pantalla": {"system", "brightness", "window", "screenshot"},
    "ventana": {"window", "control", "focus", "minimize", "maximize", "close"},
    "ventanas": {"window", "control", "list"},
    "enfoca": {"window", "focus"},
    "minimiza": {"window", "minimize"},
    "maximiza": {"window", "maximize"},
    "cierra": {"window", "close", "session"},
    "cerrar": {"window", "close", "session"},
    # Browser & Integrations
    "web": {"browser", "open", "search", "page"},
    "pagina": {"browser", "page", "open"},
    "navegador": {"browser", "open", "search"},
    "calendario": {"calendar", "events", "availability"},
    "evento": {"calendar", "event", "create", "update", "delete"},
    "eventos": {"calendar", "list", "events"},
    "disponibilidad": {"calendar", "availability"},
    "whatsapp": {"whatsapp", "send", "message", "templates"},
    "mensaje": {"whatsapp", "send", "text"},
}

_FOLLOWUP_WORKFLOW_TOOLS: dict[str, tuple[str, ...]] = {
    "propose_organize": ("apply_organize", "discard_organize"),
    "propose_academic_migration": (
        "update_academic_migration",
        "apply_academic_migration",
        "discard_academic_migration",
        "move_file",
    ),
    "update_academic_migration": (
        "apply_academic_migration",
        "discard_academic_migration",
    ),
    "save_study_record": ("confirm_study_record", "discard_study_record"),
    "list_dir": ("read_text_file", "find_files", "move_file", "create_directory"),
    "find_files": ("read_text_file", "list_dir", "move_file", "trash_file"),
    "list_vault": ("read_note", "search_knowledge", "capture_inbox", "create_inbox_report"),
    "browser_open": ("browser_get_page", "browser_click", "browser_fill", "browser_scroll"),
    "browser_search": ("browser_get_page", "browser_click", "browser_open"),
}

_MOVE_SRC_ALIASES = ("src", "source", "source_path")
_MOVE_DST_ALIASES = ("dst", "destination", "destination_path")


def fold_tokens(value: str) -> set[str]:
    """Normalize text to ASCII lowercase tokens plus light Spanish/English stems."""
    norm = unicodedata.normalize("NFKD", (value or "").casefold())
    plain = "".join(c for c in norm if not unicodedata.combining(c))
    raw_tokens = set(re.findall(r"[a-z0-9]+", plain))
    out = set(raw_tokens)
    for tok in raw_tokens:
        if len(tok) > 4 and tok.endswith("es"):
            out.add(tok[:-2])
        elif len(tok) > 3 and tok.endswith("s"):
            out.add(tok[:-1])
    return out


def expand_query_tokens(query: str) -> set[str]:
    """Expand normalized query tokens with Spanish-to-English MCP tool vocabulary."""
    stop = {
        "a", "al", "algo", "con", "de", "del", "el", "en",
        "la", "las", "lo", "los", "mi", "mis", "para", "por",
        "que", "quiero", "un", "una", "uno", "y",
        "the", "to", "and", "for", "with", "please",
    }
    tokens = fold_tokens(query) - stop
    if not tokens:
        return set()
    expanded = set(tokens)
    for tok in tokens:
        expanded.update(_SPANISH_SYNONYMS.get(tok, set()))
    return expanded


def _matches_type(value: Any, node: dict[str, Any]) -> bool:
    if value is None:
        return node.get("nullable") is True
    expected = str(node.get("type", "string")).lower()
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "array":
        if not isinstance(value, list):
            return False
        item_schema = node.get("items")
        if isinstance(item_schema, dict):
            return all(_matches_type(el, item_schema) for el in value)
        return True
    if expected == "object":
        return isinstance(value, dict)
    return True


def _adapt_move_file_args(arguments: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """Explicit centralized adapter for pc.move_file legacy parameter names."""
    allowed = set(_MOVE_SRC_ALIASES) | set(_MOVE_DST_ALIASES)
    unknown = sorted(k for k in arguments if k not in allowed)
    if unknown:
        return dict(arguments), (
            f"Parámetros desconocidos en move_file: {', '.join(unknown)}. Usa únicamente 'src' y 'dst'."
        )

    def _resolve(aliases: tuple[str, ...], canonical: str) -> tuple[str | None, str | None]:
        found: list[tuple[str, str]] = []
        for alias in aliases:
            if alias in arguments and arguments[alias] is not None:
                raw_val = arguments[alias]
                if not isinstance(raw_val, str) or not raw_val.strip():
                    return None, f"El parámetro '{alias}' de move_file debe ser una ruta de texto no vacía."
                found.append((alias, raw_val.strip()))
        if not found:
            return None, f"Falta el parámetro obligatorio '{canonical}' en move_file (contrato: src, dst)."
        if len({val for _, val in found}) > 1:
            names = ", ".join(k for k, _ in found)
            return None, f"Argumentos contradictorios para '{canonical}' en move_file ({names})."
        return found[0][1], None

    src_val, src_err = _resolve(_MOVE_SRC_ALIASES, "src")
    if src_err:
        return dict(arguments), src_err
    dst_val, dst_err = _resolve(_MOVE_DST_ALIASES, "dst")
    if dst_err:
        return dict(arguments), dst_err
    assert src_val is not None and dst_val is not None
    return {"src": src_val, "dst": dst_val}, None


def validate_and_normalize_arguments(
    spec: ToolSpec, arguments: Any
) -> tuple[dict[str, Any], str | None]:
    """Validate and normalize tool arguments against a single centralized ToolSpec contract."""
    if not isinstance(arguments, dict):
        return {}, f"Los argumentos para '{spec.exposed_name}' deben ser un objeto JSON."

    normalized = dict(arguments)
    if spec.server_name == "pc" and spec.original_name == "move_file":
        normalized, adapt_err = _adapt_move_file_args(normalized)
        if adapt_err is not None:
            return normalized, adapt_err

    schema = spec.parameters_schema
    if not schema or not isinstance(schema, dict):
        return normalized, None

    has_props_key = "properties" in schema and isinstance(schema.get("properties"), dict)
    props: dict[str, Any] = schema["properties"] if has_props_key else {}
    disallow_extra = schema.get("additionalProperties") is False or bool(props)
    if (has_props_key and disallow_extra) or (schema.get("additionalProperties") is False):
        unknown = sorted(k for k in normalized if k not in props)
        if unknown:
            if props:
                expected_list = ", ".join(sorted(props))
                return normalized, (
                    f"Argumento(s) no permitido(s) para '{spec.exposed_name}': {', '.join(unknown)}. "
                    f"Parámetros válidos: {expected_list}."
                )
            extra = ", ".join(unknown)
            return normalized, f"'{spec.exposed_name}' no acepta argumentos (recibidos: {extra})."

    for req in schema.get("required") or []:
        if req not in normalized or normalized[req] is None:
            return normalized, f"Falta el argumento obligatorio '{req}' para '{spec.exposed_name}'."

    for key, val in normalized.items():
        prop_schema = props.get(key)
        if not isinstance(prop_schema, dict):
            continue
        if not _matches_type(val, prop_schema):
            expected_type = prop_schema.get("type", "string")
            return normalized, (
                f"Tipo inválido para '{key}' en '{spec.exposed_name}': se esperaba {expected_type}."
            )
        enum_vals = prop_schema.get("enum")
        if isinstance(enum_vals, list) and enum_vals and val not in enum_vals:
            return normalized, (
                f"Valor inválido para '{key}' en '{spec.exposed_name}': debe ser uno de {enum_vals}."
            )

    return normalized, None


def requires_confirmation_for_call(spec: ToolSpec, arguments: dict[str, Any]) -> bool:
    """True if tool metadata OR specific high-risk action arguments require user approval."""
    if spec.requires_confirmation:
        return True
    if (
        spec.server_name == "pc"
        and spec.original_name == "window_control"
        and str(arguments.get("action") or "").strip().lower() == "close_window"
    ):
        return True
    return False


class CapabilityRegistry:
    """Single source of truth for authorized MCP tools, dynamic selection, and contracts."""

    def __init__(self, registry: Any) -> None:
        self._registry = registry

    def authorized_specs(self) -> dict[str, ToolSpec]:
        return {
            name: spec
            for name, spec in self._registry.specs.items()
            if self._registry.is_authorized(name)
        }

    def search(self, query: str, *, limit: int = 6) -> list[ToolSpec]:
        if limit <= 0:
            return []
        specs = self.authorized_specs()
        if not specs:
            return []
        expanded = expand_query_tokens(query)
        if not expanded:
            return []

        ranked: list[tuple[int, int, ToolSpec]] = []
        for pos, spec in enumerate(specs.values()):
            name_tokens = fold_tokens(spec.exposed_name)
            server_tokens = fold_tokens(spec.server_name)
            desc_tokens = fold_tokens(spec.description)
            cap_tokens = fold_tokens(" ".join(spec.security.capabilities))
            param_tokens = fold_tokens(
                " ".join((spec.parameters_schema or {}).get("properties", {}).keys())
            )
            score = (
                6 * len(expanded & name_tokens)
                + 2 * len(expanded & server_tokens)
                + 2 * len(expanded & cap_tokens)
                + len(expanded & desc_tokens)
                + len(expanded & param_tokens)
            )
            if score:
                ranked.append((score, -pos, spec))
        ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in ranked[:limit]]

    def expand_followups(self, selected: set[str]) -> set[str]:
        """Include natural next-step tools for any selected/used workflow tools."""
        authorized = self.authorized_specs()
        expanded = set(selected)
        for name in list(selected):
            for followup in _FOLLOWUP_WORKFLOW_TOOLS.get(name, ()):
                if followup in authorized:
                    expanded.add(followup)
        return expanded
