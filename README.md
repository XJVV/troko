# Troko

Troko is a local-first Spanish voice assistant composed of five Python packages:

- **troko-agent**: conversation orchestration, LLM cascade, audio pipeline, state machine, security policy, durable operation journal and WebSocket gateway.
- **mcp-vitaos**: MCP tools for the Obsidian VitaOS vault, tasks, projects and study records.
- **mcp-pc-control**: policy-constrained desktop, media, system and file operations.
- **mcp-browser**: isolated Playwright browser MCP with URL/SSRF checks, extraction, interaction and bounded downloads.
- **mcp-integrations**: official Google Calendar API and WhatsApp Business Cloud API integrations, plus a separate signed webhook receiver.

The Agent launches MCP servers over stdio and coordinates a centralized `CapabilityRegistry` (single source of truth for per-request tool exposure, dynamic discovery and centralized argument contracts). Desktop GUI and ESP32-S3 hardware software clients connect through its WebSocket gateway (`troko_agent/clients/`). Browser and Integrations are defined but disabled in `troko-agent/servers.json` until their environments and provider credentials are configured. Physical hardware is excluded from this repository.

## Requirements

- Fedora/Linux for desktop integrations.
- Python 3.12 for troko-agent and the new optional MCP packages; Python 3.11+ for VitaOS and PC Control.
- Google AI Studio API key; Groq is optional.
- Obsidian with Local REST API for VitaOS features.
- Whisper/Piper models and audio hardware for voice mode. Text mode does not require audio.
- Chromium installed through Playwright if Browser MCP is enabled.
- Google OAuth credentials and/or a Meta WhatsApp Business Platform account only if Integrations MCP is enabled.

## Installation

Create one virtual environment per package:

```bash
cd troko-agent && python3.12 -m venv .venv && .venv/bin/pip install -e ".[dev]"
cd ../mcp-vitaos && python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
cd ../mcp-pc-control && python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
cd ../mcp-browser && python3.12 -m venv .venv && .venv/bin/pip install -e ".[dev]" && .venv/bin/playwright install chromium
cd ../mcp-integrations && python3.12 -m venv .venv && .venv/bin/pip install -e ".[dev]"
```

Configure `troko-agent/.env` from `troko-agent/.env.example`. Review `servers.json`, `security.json` and `policies.json`; put any personal permission grants in the ignored `security.local.json`. Browser and Integrations remain disabled until installed and deliberately enabled. When enabling either, regenerate the static catalog from `troko-agent`:

```bash
.venv/bin/python scripts/export_mcp_catalog.py --output tool_catalog.json
```

Then review the catalog diff and confirm every new tool has explicit metadata and a local allow rule. Integrations additionally require explicit entries in `security.local.json`'s `granted_permissions` after provider OAuth/API scopes are configured. Never commit API keys, tokens, private keys or local vault paths.

## Run

```bash
cd troko-agent
.venv/bin/troko --text
# Gateway WebSocket headless:
.venv/bin/troko --serve
# Gateway + GUI web local (127.0.0.1) + consola o simulador ESP32-S3:
.venv/bin/troko --serve --gui
.venv/bin/troko --serve --gui --hardware-sim
.venv/bin/troko --text --gui
```

The gateway defaults to 127.0.0.1:8765 and requires separate GUI/hardware tokens (at least 32 characters). Loopback can use ws://. **Any non-loopback bind requires TLS**: set WS_TLS_CERTFILE and WS_TLS_KEYFILE to a PEM certificate and matching private key for wss://. Alternatively, bind only to 127.0.0.1 and terminate TLS at a trusted reverse proxy. Never expose plaintext WebSocket to an untrusted network.

## Tests

```bash
(cd troko-agent && .venv/bin/pytest -q)
(cd mcp-vitaos && .venv/bin/pytest -q)
(cd mcp-pc-control && .venv/bin/pytest -q)
(cd mcp-browser && .venv/bin/pytest -q)
(cd mcp-integrations && .venv/bin/pytest -q)
```

Or run `scripts/test_all.sh` after creating all five environments. GitHub Actions runs all five suites on pushes and pull requests to main.

## Technical documentation

- [Operations and secure deployment](docs/operations.md)
- [Security and execution control plane](docs/security-and-operations.md)
- [Reliability, idempotency and recovery strategy](docs/reliability-and-recovery.md)
- [MCP VitaOS design](docs/designs/01_mcp_vitaos.md)
- [Voice agent design](docs/designs/02_voice_agent.md)
- [MCP PC Control](mcp-pc-control/README.md)
- [MCP VitaOS](mcp-vitaos/README.md)
- [Browser MCP](mcp-browser/README.md)
- [Integrations MCP](mcp-integrations/README.md)

## Security model

MCP server annotations and LLM instructions are not a security boundary. The local registry enforces explicit default-deny policies, the Agent holds high-risk calls for single-use confirmation, and subprocess environments are isolated. MCP servers must still enforce their own filesystem, vault, browser and provider boundaries. Review allowed roots, provider scopes, `security.json` and `policies.json` before enabling writes or external communications.
