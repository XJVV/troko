# Troko Integrations MCP

Uses official Google Calendar API and Meta WhatsApp Business Platform Cloud API only. Configure credentials through an external secret manager/environment, never in versioned JSON or prompts.

Google Calendar variables: `GOOGLE_ACCESS_TOKEN` (short-lived deployment token), or `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REFRESH_TOKEN`. Use the narrow Calendar scopes required by the deployment. The OAuth helper refreshes tokens in memory; refresh tokens are not persisted by this package.

WhatsApp variables: `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_BUSINESS_ACCOUNT_ID`, required `WHATSAPP_GRAPH_VERSION` (set the currently supported version from Meta developer documentation). Message status is webhook-driven; the Graph API does not provide a generic message-status read endpoint. Sending requires an approved template outside the customer-service window.

Write/delete actions must be gated by Troko's local confirmation and authorization policy. The MCP metadata is not itself authorization.


## WhatsApp webhook

Run `uvicorn mcp_integrations.webhook:app --host 0.0.0.0 --port 8787` behind HTTPS. Set `WHATSAPP_WEBHOOK_VERIFY_TOKEN`, `META_APP_SECRET`, and optionally `WHATSAPP_WEBHOOK_DB`. GET verification uses Meta's challenge flow; POST requests require `X-Hub-Signature-256`. Changes are deduplicated into a private SQLite event store. Expose only through a trusted HTTPS reverse proxy.

Google OAuth consent/token provisioning is external to this MCP package; the refresh helper does not launch an interactive browser consent flow. Prefer the narrow `https://www.googleapis.com/auth/calendar.readonly` scope for read-only use, and add `https://www.googleapis.com/auth/calendar.events` only when event creation/update/deletion is deliberately enabled. The Meta app token should receive only the WhatsApp Business scopes required by the enabled tools (typically `whatsapp_business_messaging` and/or `whatsapp_business_management`). Troko's `calendar.read`, `calendar.write`, `whatsapp.read`, and `whatsapp.send` grants are a second local authorization gate; they do not replace provider-side OAuth scopes.
