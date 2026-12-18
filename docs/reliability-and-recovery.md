# Reliability, idempotency and recovery strategy

Status: **SQLite conversation history, operation journal, and redacted audit events implemented. Provider-side exactly-once/idempotency receipts remain pending.**

## Current behavior

- Canonical conversation history is stored locally in SQLite and restored during `TrokoAgent.initialize()`. Long conversations compact oldest messages into `CanonicalHistory.summarized_prefix` before provider dispatch.
- The database defaults to `$XDG_STATE_HOME/troko/agent.sqlite3`, falling back to `~/.local/state/troko/agent.sqlite3`.
- Interrupted turns (`asyncio.CancelledError`), LLM contract errors (`tool_use_failed` / `MALFORMED_FUNCTION_CALL`), and dead MCP stdio transports are isolated cleanly: turns roll back, contract errors trigger bounded in-turn recovery without penalizing provider cooldowns, and dead stdio client sessions are evicted and reconnected on demand.
- Academic migrations (`propose_academic_migration` / `update_academic_migration` / `apply_academic_migration` / `undo_academic_migration`) use `MAX_SCAN_FILES = 2000` cursor pagination with explicit incomplete-inventory signaling, per-move durable state persistence (`pending` -> `moving` -> `moved`/`failed`/`uncertain`) with disk reconciliation and safe resume (`recover`/`apply`) to prevent duplicate moves, post-move SHA-256 verification, verified Inbox Markdown reports, and partial-restoration-safe `undo()` that only sets `undone_at` once zero moved/uncertain items remain unresolved.
- SQLite uses WAL, foreign keys, a bounded busy timeout, `synchronous=FULL`, schema versioning for conversation history, and transactional history replacement.
- Newly created state directories use owner-only permissions (0700); the database and process lock files use 0600.
- An exclusive OS file lock prevents two Troko processes from writing stale history snapshots to the same database.
- Persisted history is bounded by the configured message retention, 256 KB per message and 16 MB total per snapshot.
- The journal is plaintext local state, not encrypted or a secret vault. Use OS/disk encryption and never send passwords or secrets to Troko.
- Only provider-independent canonical messages are stored; provider-native payloads and settings credentials are excluded.
- Pending confirmations and runtime state remain in memory. Their argument digest is checked before approval, action IDs are one-use, and all pending approvals are discarded on restart.
- The operation journal records tool intent before MCP dispatch, redacted arguments, state transitions, result/error summaries, and optional idempotency keys.
- The audit table stores redacted confirmation-requested/approved/rejected/expired and operation-created/denied/started/finished/recovered events in the same SQLite database.
- Interrupted `running` operations become `uncertain`; `created`, `authorized`, `ready`, and `pending_confirmation` operations are cancelled on restart. No uncertain operation is replayed automatically.
- PC Control continues to persist move/trash undo records as JSON. The journal does not replace the resource-specific undo ledger.

## Operation journal

Tables: `operations`, `operation_events`, and `operation_schema`. Lifecycle:

`created -> authorized -> pending_confirmation/ready -> running -> succeeded/failed/uncertain/cancelled`

The current registry integration creates a durable operation record before asking the user to approve a high-risk call, attaches the one-use confirmation action ID, and persists authorization, pending-confirmation, ready, running, and terminal state. Non-confirmed calls are journaled before MCP dispatch. Tool arguments and results are redacted before storage. The journal's unique idempotency-key index prevents duplicate keys inside Troko, but the current MCP protocol does not yet pass those keys through to all providers or servers.

## Remaining provider-side idempotency protocol

The following remains pending:

1. Pass the operation ID/idempotency key to every mutating MCP provider.
2. Persist the key, normalized argument hash, and result at the service that owns the side effect.
3. Return the prior result for the same key and payload; reject a key reused with different arguments.
4. Reconcile `uncertain` operations against provider receipts/resource state before allowing a retry.

Exactly-once execution cannot be guaranteed by the Agent database alone. External APIs may perform an action while a response is lost; those cases remain uncertain until reconciled.

## Browser and integrations reliability

- Browser contexts are isolated by session; all navigation and subresource requests pass URL validation. Private, loopback, link-local and reserved addresses are blocked by default. Downloads are bounded and saved with restrictive permissions.
- Google Calendar uses OAuth refresh in memory, bounded HTTP timeouts, retry/backoff, per-host pacing, and a circuit breaker. ETags are supported for update/delete conflict detection.
- WhatsApp uses the official Cloud API. Message status is webhook-driven; webhook requests require Meta HMAC signature validation and event changes are deduplicated in a private SQLite store.
- Calendar writes/deletes and WhatsApp sends require local permissions and user confirmation. Credentials are injected only into the Integrations MCP process.

## Operational limitations

- The local SQLite journal is not encrypted and is not a backup.
- OAuth token refresh values are not persisted by the integration package; inject them through an external secret manager/environment.
- WhatsApp webhook must be reachable over HTTPS through a trusted reverse proxy.
- Browser SSRF controls reduce risk but do not replace network-level egress restrictions or a dedicated outbound proxy.
