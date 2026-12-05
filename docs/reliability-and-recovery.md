# Reliability, idempotency and recovery strategy

Status: **SQLite conversation journal implemented; cross-server idempotency and durable operation receipts remain pending.**

## Current behavior

- Canonical conversation history is stored locally in SQLite and restored during TrokoAgent.initialize().
- The database defaults to $XDG_STATE_HOME/troko/agent.sqlite3, falling back to ~/.local/state/troko/agent.sqlite3. Override it with AGENT_DB_PATH.
- SQLite uses WAL, foreign keys, a bounded busy timeout, synchronous=FULL, schema versioning and transactional history replacement.
- Newly created state directories use owner-only permissions (0700); the database and process lock files use 0600.
- An exclusive OS file lock prevents two Troko processes from writing stale history snapshots to the same database.
- Persisted history is limited by MAX_PERSISTED_HISTORY_MESSAGES (default 500), 256 KB per message and 16 MB total per snapshot.
- The journal is plaintext local state, not encrypted or a secret vault. Conversation text and tool results are stored locally; use OS/disk encryption and do not send passwords or secrets to Troko.
- Only provider-independent CanonicalMessage data is stored. Provider-native Gemini google_raw_content and runtime configuration values such as API keys, WebSocket tokens and TLS private keys are not copied from settings into the journal. User-provided text or tool output may still contain sensitive information.
- Pending confirmations and runtime state remain in memory. On restart, pending confirmations are discarded and runtime state starts at IDLE. An old approval is never restored as executable authorization.
- PC Control persists move/trash undo records as JSON. A new FileActions instance can recover and undo a completed action.
- Repeating create_directory is naturally idempotent.
- Replaying a completed move with its original source path fails safely because the source no longer exists; it does not duplicate or overwrite the destination.
- A timeout can leave an ambiguous result if the side effect happened but its response was lost. Current MCP tools do not share a general idempotency-key contract.

## SQLite journal implemented

The current schema contains:

| Table | Purpose |
|---|---|
| conversations | Conversation identity and timestamps |
| messages | Ordered JSON snapshots of canonical messages |

Each history mutation is committed transactionally. The journal retains the newest configured number of messages. Corrupt history and unsupported future schema versions fail startup rather than silently resetting the conversation.

The database is local application state, not a backup. Users should include this file in their own backup strategy if they need long-term retention.

## Remaining idempotent operation protocol

The following is a target design, **not implemented yet**:

1. Generate a UUID operation ID before dispatching a mutating tool.
2. Persist an intent row and commit it before calling MCP.
3. Pass the same operation ID to the MCP tool as an idempotency key.
4. The server stores the key, normalized argument hash and result durably. Same key and same hash returns the original result; same key with different arguments is rejected.
5. Persist the receipt and mark the operation completed transactionally.
6. Retry side-effecting tools only after server-side deduplication is available.

For filesystem operations, use atomic no-overwrite primitives and reconcile source, destination and operation metadata after a crash. Never blindly repeat move/trash.

For Obsidian writes, reserve the operation ID before creating the note. On retry, verify the existing note's content hash; return the prior result only for the same payload.

## Restart recovery rules

Implemented:
- Restore recent canonical messages subject to the configured retention limit.
- Reset transient state (listening/thinking/speaking/streaming) to IDLE.
- Discard pending confirmations. A previous spoken or typed "yes" is never approval after restart.
- Mark tool calls without a recorded result as interrupted/uncertain in the restored history. Troko is instructed not to replay them automatically.
- Add an explicit recovery notice when the latest conversation was waiting for a confirmation that no longer exists.

Still pending with the future operation journal:
- Mark operations left in intent/executing as outcome_unknown.
- Reconcile outcome_unknown against the MCP idempotency ledger and actual resource state.
- If reconciliation is impossible, explain the uncertainty and require a fresh user decision. Never auto-replay destructive actions.
- Expire abandoned staging drafts using a documented retention period.

## Rollout

1. **Baseline:** WSS for external binds, CI for all packages, replay/recovery tests for the existing file-operation journal, and this design.
2. **Conversation journal:** SQLite schema, canonical-history serialization, startup restore, retention, permissions and recovery tests — implemented.
3. **Operation journal:** durable operation IDs and receipts in the agent and mutating PC Control/VitaOS tools — pending.
4. **Fault injection:** test crashes before dispatch, after side effect, before receipt persistence and during recovery — pending.
5. **Operations:** document backup/restore, retention, integrity checks and diagnostics — pending.

Exactly-once execution cannot be guaranteed by the agent database alone. It requires idempotency enforcement by the service that owns each side effect.
