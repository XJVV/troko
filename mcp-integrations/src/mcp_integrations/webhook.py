"""Optional FastAPI receiver for official WhatsApp Cloud API webhooks."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

VERIFY_TOKEN = os.environ.get("WHATSAPP_WEBHOOK_VERIFY_TOKEN", "")
APP_SECRET = os.environ.get("META_APP_SECRET", "")
DB_PATH = Path(
    os.environ.get("WHATSAPP_WEBHOOK_DB", "~/.local/state/troko/whatsapp-webhooks.sqlite3")
).expanduser()
app = FastAPI(title="Troko WhatsApp Webhook")


def _db_path() -> Path:
    configured = os.environ.get("WHATSAPP_WEBHOOK_DB")
    return Path(configured).expanduser() if configured else DB_PATH


def _init_db() -> Path:
    db_path = _db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(db_path, timeout=5)) as db:
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute(
            "CREATE TABLE IF NOT EXISTS webhook_events ("
            "event_id TEXT PRIMARY KEY, "
            "received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "payload_json TEXT NOT NULL)"
        )
        db.commit()
    db_path.chmod(0o600)
    return db_path


def _valid_signature(raw: bytes, signature: str | None) -> bool:
    secret = os.environ.get("META_APP_SECRET") or APP_SECRET
    if not secret or not signature or not signature.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


@app.get("/webhook")
async def verify(
    mode: str | None = Query(default=None, alias="hub.mode"),
    challenge: str | None = Query(default=None, alias="hub.challenge"),
    verify_token: str | None = Query(default=None, alias="hub.verify_token"),
):
    expected_token = os.environ.get("WHATSAPP_WEBHOOK_VERIFY_TOKEN") or VERIFY_TOKEN
    if mode == "subscribe" and expected_token and hmac.compare_digest(verify_token or "", expected_token):
        return PlainTextResponse(challenge or "")
    raise HTTPException(status_code=403, detail="Webhook verification failed")


@app.post("/webhook")
async def receive(request: Request, x_hub_signature_256: str | None = Header(default=None)):
    raw = await request.body()
    if not _valid_signature(raw, x_hub_signature_256):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")
    try:
        payload = json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Webhook payload must be an object")
    db_path = _init_db()
    # WhatsApp payloads do not supply one universal event id. Deduplicate each change by a
    # stable hash of its canonical JSON representation.
    changes = []
    for entry in payload.get("entry", []):
        if isinstance(entry, dict):
            for change in entry.get("changes", []):
                changes.append(change)
    inserted = 0
    with closing(sqlite3.connect(db_path, timeout=5)) as db:
        db.execute("PRAGMA busy_timeout=5000")
        for change in changes:
            canonical = json.dumps(change, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            event_id = hashlib.sha256(canonical.encode()).hexdigest()
            cur = db.execute(
                "INSERT OR IGNORE INTO webhook_events(event_id,payload_json) VALUES(?,?)",
                (event_id, canonical),
            )
            inserted += cur.rowcount
        db.commit()
    return {"ok": True, "accepted": inserted, "duplicates": len(changes) - inserted}
