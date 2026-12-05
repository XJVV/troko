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

## Ejecución

### Como servidor stdio (para MCP clients como Antigravity / Claude)

```bash
python -m mcp_vitaos.server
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
