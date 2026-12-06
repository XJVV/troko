"""Optional FastAPI receiver for official WhatsApp Cloud API webhooks."""
from __future__ import annotations
import hashlib, hmac, json, os, sqlite3
from pathlib import Path
from fastapi import FastAPI, Header, HTTPException, Request, Query
from fastapi.responses import PlainTextResponse

VERIFY_TOKEN=os.environ.get("WHATSAPP_WEBHOOK_VERIFY_TOKEN","")
APP_SECRET=os.environ.get("META_APP_SECRET","")
DB_PATH=Path(os.environ.get("WHATSAPP_WEBHOOK_DB","~/.local/state/troko/whatsapp-webhooks.sqlite3")).expanduser()
app=FastAPI(title="Troko WhatsApp Webhook")

def _init_db():
    DB_PATH.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    with sqlite3.connect(DB_PATH) as db:
        db.execute("CREATE TABLE IF NOT EXISTS webhook_events (event_id TEXT PRIMARY KEY, received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, payload_json TEXT NOT NULL)")
    DB_PATH.chmod(0o600)

def _valid_signature(raw:bytes, signature:str|None)->bool:
    if not APP_SECRET or not signature or not signature.startswith("sha256="): return False
    expected="sha256="+hmac.new(APP_SECRET.encode(),raw,hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected,signature)

@app.get("/webhook")
async def verify(mode:str|None=Query(default=None,alias="hub.mode"), challenge:str|None=Query(default=None,alias="hub.challenge"), verify_token:str|None=Query(default=None,alias="hub.verify_token")):
    if mode=="subscribe" and VERIFY_TOKEN and hmac.compare_digest(verify_token or "",VERIFY_TOKEN): return PlainTextResponse(challenge or "")
    raise HTTPException(status_code=403,detail="Webhook verification failed")

@app.post("/webhook")
async def receive(request:Request, x_hub_signature_256:str|None=Header(default=None)):
    raw=await request.body()
    if not _valid_signature(raw,x_hub_signature_256): raise HTTPException(status_code=401,detail="Invalid webhook signature")
    try: payload=json.loads(raw)
    except ValueError: raise HTTPException(status_code=400,detail="Invalid JSON")
    if not isinstance(payload,dict): raise HTTPException(status_code=400,detail="Webhook payload must be an object")
    _init_db()
    # WhatsApp payloads do not supply one universal event id. Deduplicate each change by a
    # stable hash of its canonical JSON representation.
    changes=[]
    for entry in payload.get("entry",[]):
        for change in entry.get("changes",[]): changes.append(change)
    inserted=0
    with sqlite3.connect(DB_PATH) as db:
        for change in changes:
            canonical=json.dumps(change,sort_keys=True,separators=(",",":"),ensure_ascii=False)
            event_id=hashlib.sha256(canonical.encode()).hexdigest()
            cur=db.execute("INSERT OR IGNORE INTO webhook_events(event_id,payload_json) VALUES(?,?)",(event_id,canonical))
            inserted+=cur.rowcount
    return {"ok":True,"accepted":inserted,"duplicates":len(changes)-inserted}
