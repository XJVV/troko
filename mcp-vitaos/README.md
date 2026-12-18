# MCP VitaOS

MCP server exposing the VitaOS Obsidian vault as tools over the Model Context Protocol (MCP).

## Requisitos

- Python >= 3.11
- Obsidian con el plugin [Obsidian Local REST API](https://github.com/coddingtonbear/obsidian-local-rest-api) activado
- Bóveda de Obsidian VitaOS

## Instalación

```bash
cd mcp-vitaos
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

## Configuración

Copia `.env.example` a `.env` y configura tus variables:

```bash
cp .env.example .env
```

Edita `.env` con:
- `OBSIDIAN_API_KEY`: Tu API key generada en los ajustes del plugin Local REST API en Obsidian.
- `OBSIDIAN_BASE_URL`: URL base del plugin (por defecto `https://127.0.0.1:27124`).
- `VAULT_ROOT`: Ruta absoluta a tu bóveda `VitaOS`.
- `STUDY_PROGRAM`: (Opcional) Programa académico para los registros de estudio; por defecto `Mecatrónica`.
- `STAGING_DIR`: (Opcional) Ruta de staging; por defecto `{VAULT_ROOT}/.mcp_staging`.

`OBSIDIAN_BASE_URL` debe usar HTTPS. Para el certificado autofirmado del plugin local,
la verificación TLS solo se desactiva en `localhost` o loopback; los endpoints remotos
validan el certificado TLS normalmente.

## Herramientas MCP (13 herramientas)

- **Bóveda y conocimiento**: `list_vault`, `read_note` (resolución directa y recursiva en `04 Estudios/`, `06 Evidence/`, `07 Reviews/`, `99 Templates/`), `search_knowledge`.
- **Inbox**: `capture_inbox`, `create_inbox_report` (escritura de reportes en `01 Inbox/` evitando colisiones `409`).
- **Tareas y proyectos**: `get_tasks_today`, `list_projects`, `get_project_status`.
- **Estudio**: `start_study_session`, `save_study_record`, `confirm_study_record`, `discard_study_record`, `list_study_records`.

`ObsidianClient.patch_file(...)` está implementado para actualizaciones parciales sobre encabezados/bloques/frontmatter.

## Ejecución

### Como servidor stdio (para MCP clients como Antigravity / Claude)

```bash
python -m mcp_vitaos.server
```

Ejemplo de registro en `mcp_config.json` (Antigravity / cliente MCP):

```json
{
  "mcpServers": {
    "mcp-vitaos": {
      "command": "/ruta/a/mcp-vitaos/.venv/bin/python",
      "args": ["-m", "mcp_vitaos.server"],
      "cwd": "/ruta/a/mcp-vitaos"
    }
  }
}
```

o con FastMCP CLI:

```bash
fastmcp run src/mcp_vitaos/server.py
```

## Pruebas y Linters

```bash
pytest tests/ -v
ruff check src/ tests/
ruff format --check src/ tests/
```
