from __future__ import annotations
import hashlib, hmac, importlib, json
from fastapi.testclient import TestClient
import mcp_integrations.webhook as webhook

def test_whatsapp_webhook_verifies_signature_and_deduplicates(tmp_path, monkeypatch):
    monkeypatch.setenv("WHATSAPP_WEBHOOK_VERIFY_TOKEN", "verify-me")
    monkeypatch.setenv("META_APP_SECRET", "test-app-secret")
    monkeypatch.setenv("WHATSAPP_WEBHOOK_DB", str(tmp_path/"webhook.sqlite3"))
    module=importlib.reload(webhook)
    client=TestClient(module.app)

    verified=client.get("/webhook",params={"hub.mode":"subscribe","hub.challenge":"challenge-1","hub.verify_token":"verify-me"})
    assert verified.status_code==200 and verified.text=="challenge-1"

    payload={"entry":[{"changes":[{"value":{"statuses":[{"id":"wamid.1","status":"delivered"}]}}]}]}
    raw=json.dumps(payload,separators=(",",":")).encode()
    signature="sha256="+hmac.new(b"test-app-secret",raw,hashlib.sha256).hexdigest()
    first=client.post("/webhook",content=raw,headers={"X-Hub-Signature-256":signature})
    second=client.post("/webhook",content=raw,headers={"X-Hub-Signature-256":signature})
    invalid=client.post("/webhook",content=raw,headers={"X-Hub-Signature-256":"sha256=bad"})

    assert first.status_code==200 and first.json()["accepted"]==1
    assert second.status_code==200 and second.json()["duplicates"]==1
    assert invalid.status_code==401
