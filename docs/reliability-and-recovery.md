# Reliability, idempotency and recovery strategy

Status: **design decision and implementation plan**. Durable conversation persistence and
cross-server idempotency are not implemented by this change.

## Current behavior

- Canonical conversation history is in memory and is cleared by TrokoAgent.initialize().
- Agent state and pending confirmations are in memory. A pending confirmation expires after
  five minutes; restart also loses it. Old approvals must never be reconstructed as executable actions.
- PC Control persists move/trash undo records as JSON. A new FileActions instance can
  recover and undo a completed action.
- Repeating create_directory is naturally idempotent.
- Replaying a completed move with its original source path fails safely because the source
  no longer exists; it does not duplicate or overwrite the destination.
- A timeout can leave an ambiguous result if the side effect happened but its response was
  lost. Current MCP tools do not share a general idempotency-key contract.

## Target persistence design

Use SQLite as the agent's durable journal under
$XDG_STATE_HOME/troko/agent.sqlite3 (fallback ~/.local/state/troko/agent.sqlite3), never
inside the source checkout or Obsidian vault.

Enable WAL, foreign keys, bounded busy timeout and transactional updates. Use schema
migrations with a monotonically increasing version. Create the directory/database with
owner-only permissions (0700/0600).

Proposed tables:

| Table | Purpose |
|---|---|
| conversations | Conversation ID and timestamps |
| messages | Ordered provider-independent canonical messages |
| tool_operations | Operation ID, tool/server, argument hash, status and timestamps |
| tool_receipts | Result, error classification and completion timestamp |
| pending_confirmations | Display-only action metadata and expiry |

Persist only CanonicalMessage data. Do not persist Gemini google_raw_content, API keys,
WebSocket tokens or TLS private keys. Redact sensitive arguments/results and cap payload
sizes.

## Idempotent operation protocol

1. Generate a UUID operation ID before dispatching a mutating tool.
2. Persist an intent row and commit it before calling MCP.
3. Pass the same operation ID to the MCP tool as an idempotency key.
4. The server stores the key, normalized argument hash and result durably. Same key and
   same hash returns the original result; same key with different arguments is rejected.
5. Persist the receipt and mark the operation completed transactionally.
6. Retry side-effecting tools only after server-side deduplication is available.

For filesystem operations, use atomic no-overwrite primitives and reconcile source,
destination and operation metadata after a crash. Never blindly repeat move/trash.

For Obsidian writes, reserve the operation ID before creating the note. On retry, verify
the existing note's content hash; return the prior result only for the same payload.

## Restart recovery rules

- Restore recent canonical messages subject to retention and redaction.
- Reset transient state (listening/thinking/speaking/streaming) to IDLE.
- Expire all pending confirmations. A previous spoken or typed "yes" is never approval
  after restart.
- Mark operations left in intent/executing as outcome_unknown.
- Reconcile outcome_unknown against the MCP idempotency ledger and actual resource state.
- If reconciliation is impossible, explain the uncertainty and require a fresh user decision.
  Never auto-replay destructive actions.
- Expire abandoned staging drafts using a documented retention period.

## Rollout

1. **Baseline (this change):** WSS for external binds, CI for all packages, replay/recovery
   tests for the existing file-operation journal, and this design.
2. **Journal:** implement SQLite schema, migrations, canonical-history serialization and
   startup recovery; add crash/restart integration tests.
3. **Idempotency:** add operation IDs and durable deduplication to mutating PC Control and
   VitaOS tools.
4. **Fault injection:** test crashes before dispatch, after side effect, before receipt
   persistence and during recovery.
5. **Operations:** document backup/restore, retention, integrity checks and diagnostics.

Exactly-once execution cannot be guaranteed by the agent database alone. It requires
idempotency enforcement by the service that owns each side effect.
