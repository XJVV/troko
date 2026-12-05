# Troko

Troko is a local-first Spanish voice assistant composed of three Python packages:

- **troko-agent**: conversation orchestration, LLM cascade, audio pipeline, state machine and WebSocket gateway for GUI/ESP32-S3.
- **mcp-vitaos**: MCP tools for the Obsidian VitaOS vault, tasks, projects and study records.
- **mcp-pc-control**: policy-constrained desktop, media, system and file operations.

The agent launches MCP servers over stdio. GUI and hardware clients connect through its WebSocket gateway.

## Requirements

- Fedora/Linux for desktop integrations.
- Python 3.12 for troko-agent; Python 3.11+ for the MCP packages.
- Google AI Studio API key; Groq is optional.
- Obsidian with Local REST API for VitaOS features.
- Whisper/Piper models and audio hardware for voice mode. Text mode does not require audio.

## Installation

Create one virtual environment per package:

```bash
cd troko-agent && python3.12 -m venv .venv && .venv/bin/pip install -e ".[dev]"
cd ../mcp-vitaos && python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
cd ../mcp-pc-control && python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
```

Configure troko-agent/.env from troko-agent/.env.example and each MCP package from its
own .env.example. Review servers.json and pc-control.json before enabling write access.
Never commit API keys, tokens, private keys or local vault paths.

## Run

```bash
cd troko-agent
.venv/bin/troko --text
# Gateway mode:
.venv/bin/troko --serve
```

The gateway defaults to 127.0.0.1:8765 and requires separate GUI/hardware tokens
(at least 32 characters). Loopback can use ws://. **Any non-loopback bind requires TLS**:
set WS_TLS_CERTFILE and WS_TLS_KEYFILE to a PEM certificate and matching private key for
wss://. Alternatively, bind only to 127.0.0.1 and terminate TLS at a trusted reverse proxy.
Never expose plaintext WebSocket to an untrusted network.

## Tests

```bash
(cd troko-agent && .venv/bin/pytest -q)
(cd mcp-vitaos && .venv/bin/pytest -q)
(cd mcp-pc-control && .venv/bin/pytest -q)
```

Or run scripts/test_all.sh after creating all environments. GitHub Actions runs all three
suites on pushes and pull requests to main.

## Technical documentation

- [Operations and secure deployment](docs/operations.md)
- [Reliability, idempotency and recovery strategy](docs/reliability-and-recovery.md)
- [MCP VitaOS design](docs/designs/01_mcp_vitaos.md)
- [Voice agent design](docs/designs/02_voice_agent.md)
- [MCP PC Control](mcp-pc-control/README.md)
- [MCP VitaOS](mcp-vitaos/README.md)

## Security model

MCP servers must enforce their own filesystem/vault boundaries; model instructions are not
a security boundary. Mutating operations require server-side policy and explicit user
confirmation in the agent. Review allowed roots and blocked paths before enabling writes.
