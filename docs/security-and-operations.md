# Troko security and operation control plane

## Local authority

`troko-agent/security.json` is the versioned tool metadata baseline. `troko-agent/security.local.json` is an optional ignored local file for explicit permission grants. `troko-agent/policies.json` is the local authorization policy and uses `default: deny`. MCP annotations and the static MCP catalog are descriptive metadata only; they do not grant permission. Each enabled tool must have an explicit security metadata entry and matching allow rule. Missing policy matches are denied.

`requires_confirmation` is enforced by the registry entry point. Browser interactions that change page state and all Calendar writes/deletes and WhatsApp sends also require a `confirmed=true` flag at their MCP server boundary; the registry injects it only after the Agent's approval. The Agent's confirmation state machine holds the exact tool arguments in memory and consumes the pending action once; pending approvals are intentionally invalidated on restart. Calls made through the Agent after approval use the explicit confirmed registry entry point.

## Durable records

The SQLite operation journal records redacted arguments, lifecycle transitions, idempotency keys, results, and errors. A process restart changes an interrupted `running` operation to `uncertain`; it is not retried automatically. An unapproved `pending_confirmation` operation is cancelled. Audit events are stored separately in `audit_events` in the same SQLite database.

The journal does not claim exactly-once execution. Provider-side idempotency and reconciliation are required before retrying uncertain external effects.

## MCP process isolation

MCP subprocesses receive only `PATH`, `HOME`, locale/temp variables, `PYTHONUNBUFFERED`, optional `PYTHONPATH`, and variables explicitly declared in that server's `servers.json` `env` map. Values such as `${GOOGLE_REFRESH_TOKEN?}` are resolved from the Agent process environment or its adjacent `.env` file only for that server; the `?` suffix makes optional provider credentials skippable. Never put actual credentials in versioned JSON.

## Enabling optional servers

Browser and Integrations servers are present in `troko-agent/servers.json` but disabled until their isolated virtual environments are installed. Install each package, set up its own `.venv`, change its `enabled` flag to `true`, then regenerate the catalog from `troko-agent` using:

```bash
.venv/bin/python scripts/export_mcp_catalog.py --output tool_catalog.json
```

Review the resulting diff and ensure `security.json` and `policies.json` contain explicit entries for every newly exported tool before starting Troko. Browser navigation blocks private/loopback/link-local destinations by default; credential and one-time-code fields are blocked by `browser_fill`. Calendar and WhatsApp calls also require explicit grants in `security.local.json` (`calendar.read`, `calendar.write`, `whatsapp.read`, `whatsapp.send`) in addition to OAuth/API credentials. Calendar writes/deletes and WhatsApp sends require confirmation metadata and explicit local allow rules. Create `troko-agent/security.local.json` from `security.local.example.json` and keep `granted_permissions` empty until the corresponding provider scopes and business account are configured.
