"""Official Google Calendar and WhatsApp Cloud API tools."""
from __future__ import annotations
import json
import os
import sqlite3
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import AsyncIterator

from fastmcp import FastMCP
from .provider_registry import ProviderRegistry

registry=ProviderRegistry()

@asynccontextmanager
async def app_lifespan(server: FastMCP) -> AsyncIterator[None]:
    await registry.initialize()
    try:
        yield
    finally:
        await registry.close()

mcp=FastMCP("Troko Integrations MCP", lifespan=app_lifespan)
def _out(data): return json.dumps(data,ensure_ascii=False,default=str)
async def _call(provider,capability,arguments):
    try: return _out({"ok":True,"data":await registry.providers[provider].execute(capability,arguments)})
    except Exception as exc: return _out({"ok":False,"error":str(exc),"error_code":getattr(exc,"code","integration_error"),"outcome_uncertain":getattr(exc,"outcome_uncertain",False)})

@mcp.tool()
async def calendar_list_calendars(max_results:int=100)->str: return await _call("google_calendar","calendar_list_calendars",{"max_results":max_results})
@mcp.tool()
async def calendar_list_events(calendar_id:str="primary",timeMin:str|None=None,timeMax:str|None=None,q:str|None=None,pageToken:str|None=None,max_results:int=50,singleEvents:bool=True,orderBy:str="startTime",timeZone:str|None=None)->str:
    args={"calendar_id":calendar_id,"max_results":max_results,"singleEvents":singleEvents,"orderBy":orderBy}
    for k,v in {"timeMin":timeMin,"timeMax":timeMax,"q":q,"pageToken":pageToken,"timeZone":timeZone}.items():
        if v is not None: args[k]=v
    return await _call("google_calendar","calendar_list_events",args)
@mcp.tool()
async def calendar_get_event(event_id:str,calendar_id:str="primary")->str: return await _call("google_calendar","calendar_get_event",{"event_id":event_id,"calendar_id":calendar_id})
@mcp.tool()
async def calendar_check_availability(time_min:str,time_max:str,calendar_id:str="primary",time_zone:str|None=None)->str: return await _call("google_calendar","calendar_check_availability",{"time_min":time_min,"time_max":time_max,"calendar_id":calendar_id,"time_zone":time_zone})
@mcp.tool()
async def calendar_create_event(event:dict,calendar_id:str="primary",confirmed:bool=False)->str:
    if not confirmed: return _out({"ok":False,"error":"User confirmation is required","error_code":"confirmation_required"})
    return await _call("google_calendar","calendar_create_event",{"event":event,"calendar_id":calendar_id})
@mcp.tool()
async def calendar_update_event(event_id:str,event:dict,calendar_id:str="primary",etag:str|None=None,confirmed:bool=False)->str:
    if not confirmed: return _out({"ok":False,"error":"User confirmation is required","error_code":"confirmation_required"})
    return await _call("google_calendar","calendar_update_event",{"event_id":event_id,"event":event,"calendar_id":calendar_id,"etag":etag})
@mcp.tool()
async def calendar_delete_event(event_id:str,calendar_id:str="primary",etag:str|None=None,confirmed:bool=False)->str:
    if not confirmed: return _out({"ok":False,"error":"User confirmation is required","error_code":"confirmation_required"})
    return await _call("google_calendar","calendar_delete_event",{"event_id":event_id,"calendar_id":calendar_id,"etag":etag})
@mcp.tool()
async def whatsapp_send_text(to:str,text:str,confirmed:bool=False)->str:
    if not confirmed: return _out({"ok":False,"error":"User confirmation is required","error_code":"confirmation_required"})
    return await _call("whatsapp","whatsapp_send_text",{"to":to,"text":text})
@mcp.tool()
async def whatsapp_send_template(to:str,template_name:str,language:str="en_US",components:list|None=None,confirmed:bool=False)->str:
    if not confirmed: return _out({"ok":False,"error":"User confirmation is required","error_code":"confirmation_required"})
    return await _call("whatsapp","whatsapp_send_template",{"to":to,"template_name":template_name,"language":language,"components":components or []})
@mcp.tool()
async def whatsapp_send_media(to:str,media_type:str,media_url:str,caption:str="",confirmed:bool=False)->str:
    if not confirmed: return _out({"ok":False,"error":"User confirmation is required","error_code":"confirmation_required"})
    return await _call("whatsapp","whatsapp_send_media",{"to":to,"media_type":media_type,"media_url":media_url,"caption":caption})
@mcp.tool()
async def whatsapp_get_message_status(message_id:str)->str:
    """Read the latest delivery status captured from the official WhatsApp webhook."""
    db_path=Path(os.environ.get("WHATSAPP_WEBHOOK_DB","~/.local/state/troko/whatsapp-webhooks.sqlite3")).expanduser()
    if not db_path.is_file(): return _out({"ok":False,"error":"Webhook event store is not available","error_code":"webhook_store_missing"})
    with closing(sqlite3.connect(db_path, timeout=5)) as db:
        rows=db.execute("SELECT payload_json FROM webhook_events WHERE payload_json LIKE ? ORDER BY received_at DESC LIMIT 100",(f"%{message_id}%",)).fetchall()
    for (raw,) in rows:
        try: payload=json.loads(raw)
        except ValueError: continue
        for status in payload.get("value",{}).get("statuses",[]):
            if status.get("id")==message_id:
                return _out({"ok":True,"message_id":message_id,"status":status})
    return _out({"ok":False,"error":"No webhook status found for this message yet","message_id":message_id})
@mcp.tool()
async def whatsapp_list_templates(limit:int=100)->str: return await _call("whatsapp","whatsapp_list_templates",{"limit":limit})

def main(): mcp.run()
if __name__=="__main__": main()
