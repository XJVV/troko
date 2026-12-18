from __future__ import annotations

import os
import re
from typing import Any
from urllib.parse import urlsplit

from ..http.client import APIClient
from ..models import IntegrationError

_GRAPH_VERSION_RE = re.compile(r"^v\d+\.\d+$")
_NUMERIC_ID_RE = re.compile(r"^\d{4,32}$")


class WhatsAppCloudProvider:
    def __init__(self, client: APIClient | None = None):
        self.client = client or APIClient()
        self.version = os.environ.get("WHATSAPP_GRAPH_VERSION")
        self.token = os.environ.get("WHATSAPP_ACCESS_TOKEN")
        self.phone_id = os.environ.get("WHATSAPP_PHONE_NUMBER_ID")
        self.business_id = os.environ.get("WHATSAPP_BUSINESS_ACCOUNT_ID")

    def _ready(self):
        if not self.token or not self.phone_id or not self.version:
            raise IntegrationError(
                "WhatsApp Cloud API is not configured (token, phone number ID, and Graph API version are required)",
                code="whatsapp_not_configured",
            )
        if not _GRAPH_VERSION_RE.match(self.version):
            raise IntegrationError(
                "Invalid WHATSAPP_GRAPH_VERSION format (expected e.g. 'v29.0')",
                code="invalid_config",
            )
        if not _NUMERIC_ID_RE.match(self.phone_id):
            raise IntegrationError(
                "Invalid WHATSAPP_PHONE_NUMBER_ID format", code="invalid_config"
            )

    def list_capabilities(self):
        return [
            "whatsapp_send_text",
            "whatsapp_send_template",
            "whatsapp_send_media",
            "whatsapp_get_message_status",
            "whatsapp_list_templates",
        ]

    async def initialize(self):
        self._ready()

    async def health_check(self):
        self._ready()
        return await self.client.request(
            "GET",
            f"https://graph.facebook.com/{self.version}/{self.phone_id}",
            headers={"Authorization": f"Bearer {self.token}"},
            retry_safe=True,
        )

    async def execute(self, capability: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self._ready()
        headers = {"Authorization": f"Bearer {self.token}"}
        base = f"https://graph.facebook.com/{self.version}"
        if capability in {"whatsapp_send_text", "whatsapp_send_template", "whatsapp_send_media"}:
            to = arguments.get("to")
            if not isinstance(to, str) or not to.isdigit() or not (8 <= len(to) <= 15):
                raise IntegrationError(
                    "Recipient must be an international phone number in digits only",
                    code="invalid_recipient",
                )
            payload: dict[str, Any] = {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": to,
            }
            if capability == "whatsapp_send_text":
                text = str(arguments.get("text") or "").strip()
                if not text:
                    raise IntegrationError("Message text cannot be empty", code="invalid_message")
                payload.update({"type": "text", "text": {"preview_url": False, "body": text}})
            elif capability == "whatsapp_send_template":
                tpl = str(arguments.get("template_name") or "").strip()
                if not tpl:
                    raise IntegrationError("template_name is required", code="invalid_template")
                payload.update(
                    {
                        "type": "template",
                        "template": {
                            "name": tpl,
                            "language": {"code": arguments.get("language", "en_US")},
                            "components": arguments.get("components", []),
                        },
                    }
                )
            else:
                media_type = arguments.get("media_type")
                if media_type not in {"image", "video", "document", "audio", "sticker"}:
                    raise IntegrationError(
                        "Unsupported WhatsApp media type", code="invalid_media_type"
                    )
                media_url = str(arguments.get("media_url") or "").strip()
                parsed = urlsplit(media_url)
                if parsed.scheme.lower() != "https" or not parsed.netloc:
                    raise IntegrationError(
                        "WhatsApp media_url must be a valid HTTPS URL",
                        code="invalid_media_url",
                    )
                media: dict[str, Any] = {"link": media_url}
                if media_type in {"image", "video", "document"} and arguments.get("caption"):
                    media["caption"] = arguments["caption"]
                payload.update({"type": media_type, media_type: media})
            return await self.client.request(
                "POST", f"{base}/{self.phone_id}/messages", headers=headers, json=payload
            )
        if capability == "whatsapp_get_message_status":
            # Cloud API status is delivered by webhook; querying a message node is not supported.
            raise IntegrationError(
                "Message status is webhook-driven; query the local webhook event store",
                code="status_webhook_only",
            )
        if capability == "whatsapp_list_templates":
            if not self.business_id or not _NUMERIC_ID_RE.match(self.business_id):
                raise IntegrationError(
                    "WHATSAPP_BUSINESS_ACCOUNT_ID is missing or invalid",
                    code="whatsapp_not_configured",
                )
            return await self.client.request(
                "GET",
                f"{base}/{self.business_id}/message_templates",
                headers=headers,
                params={"limit": min(max(1, int(arguments.get("limit", 100))), 250)},
                retry_safe=True,
            )
        raise IntegrationError(f"Unknown WhatsApp capability: {capability}")

    async def close(self):
        await self.client.close()
