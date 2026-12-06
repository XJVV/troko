from __future__ import annotations
from typing import Any
import os
from ..http.client import APIClient
from ..models import IntegrationError

class WhatsAppCloudProvider:
    def __init__(self,client:APIClient|None=None):
        self.client=client or APIClient(); self.version=os.environ.get("WHATSAPP_GRAPH_VERSION")
        self.token=os.environ.get("WHATSAPP_ACCESS_TOKEN"); self.phone_id=os.environ.get("WHATSAPP_PHONE_NUMBER_ID"); self.business_id=os.environ.get("WHATSAPP_BUSINESS_ACCOUNT_ID")
    def _ready(self):
        if not self.token or not self.phone_id or not self.version:
            raise IntegrationError("WhatsApp Cloud API is not configured (token, phone number ID, and Graph API version are required)",code="whatsapp_not_configured")
    def list_capabilities(self): return ["whatsapp_send_text","whatsapp_send_template","whatsapp_send_media","whatsapp_get_message_status","whatsapp_list_templates"]
    async def initialize(self): self._ready()
    async def health_check(self): self._ready(); return await self.client.request("GET",f"https://graph.facebook.com/{self.version}/{self.phone_id}",headers={"Authorization":f"Bearer {self.token}"},retry_safe=True)
    async def execute(self,capability:str,arguments:dict[str,Any])->dict[str,Any]:
        self._ready(); headers={"Authorization":f"Bearer {self.token}"}; base=f"https://graph.facebook.com/{self.version}"
        if capability in {"whatsapp_send_text","whatsapp_send_template","whatsapp_send_media"}:
            to=arguments["to"]
            if not isinstance(to,str) or not to.isdigit() or not (8 <= len(to) <= 15):
                raise IntegrationError("Recipient must be an international phone number in digits only",code="invalid_recipient")
            payload={"messaging_product":"whatsapp","recipient_type":"individual","to":to}
            if capability=="whatsapp_send_text": payload.update({"type":"text","text":{"preview_url":False,"body":arguments["text"]}})
            elif capability=="whatsapp_send_template": payload.update({"type":"template","template":{"name":arguments["template_name"],"language":{"code":arguments.get("language","en_US")},"components":arguments.get("components",[])}})
            else:
                media_type=arguments["media_type"]
                if media_type not in {"image","video","document","audio","sticker"}:
                    raise IntegrationError("Unsupported WhatsApp media type",code="invalid_media_type")
                media={"link":arguments["media_url"]}
                if media_type in {"image","video","document"} and arguments.get("caption"):
                    media["caption"]=arguments["caption"]
                payload.update({"type":media_type,media_type:media})
            return await self.client.request("POST",f"{base}/{self.phone_id}/messages",headers=headers,json=payload)
        if capability=="whatsapp_get_message_status":
            # Cloud API status is delivered by webhook; querying a message node is not supported.
            raise IntegrationError("Message status is webhook-driven; query the local webhook event store",code="status_webhook_only")
        if capability=="whatsapp_list_templates":
            if not self.business_id: raise IntegrationError("WHATSAPP_BUSINESS_ACCOUNT_ID is missing")
            return await self.client.request("GET",f"{base}/{self.business_id}/message_templates",headers=headers,params={"limit":min(int(arguments.get("limit",100)),250)},retry_safe=True)
        raise IntegrationError(f"Unknown WhatsApp capability: {capability}")
    async def close(self): await self.client.close()
