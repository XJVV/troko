from __future__ import annotations
from unittest.mock import AsyncMock
import pytest
from mcp_integrations.providers.whatsapp import WhatsAppCloudProvider
from mcp_integrations.models import IntegrationError

@pytest.mark.asyncio
async def test_whatsapp_text_uses_official_cloud_api(monkeypatch):
    monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN","test-token")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID","123456")
    monkeypatch.setenv("WHATSAPP_GRAPH_VERSION","v29.0")
    provider=WhatsAppCloudProvider()
    provider.client.request=AsyncMock(return_value={"messages":[{"id":"wamid.1"}]})
    result=await provider.execute("whatsapp_send_text",{"to":"18095551234","text":"Hola"})
    assert result["messages"][0]["id"]=="wamid.1"
    args=provider.client.request.await_args
    assert args.args[:2]==("POST","https://graph.facebook.com/v29.0/123456/messages")
    assert args.kwargs["json"]["text"]["body"]=="Hola"
    assert args.kwargs["headers"]["Authorization"]=="Bearer test-token"

@pytest.mark.asyncio
async def test_whatsapp_rejects_bad_recipient(monkeypatch):
    monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN","test-token")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID","123456")
    monkeypatch.setenv("WHATSAPP_GRAPH_VERSION","v29.0")
    provider=WhatsAppCloudProvider()
    with pytest.raises(IntegrationError,match="international phone"):
        await provider.execute("whatsapp_send_text",{"to":"not-a-number","text":"x"})

@pytest.mark.asyncio
async def test_whatsapp_message_status_is_webhook_driven(monkeypatch):
    monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN","test-token")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID","123456")
    monkeypatch.setenv("WHATSAPP_GRAPH_VERSION","v29.0")
    provider=WhatsAppCloudProvider()
    with pytest.raises(IntegrationError,match="webhook-driven"):
        await provider.execute("whatsapp_get_message_status",{"message_id":"wamid.1"})

@pytest.mark.asyncio
async def test_unsafe_http_request_is_never_retried_and_marks_outcome_uncertain():
    import httpx
    from mcp_integrations.http.client import APIClient
    from mcp_integrations.models import IntegrationError
    calls=[]
    async def handler(request):
        calls.append(request)
        return httpx.Response(500,json={"error":"server failed"})
    client=APIClient(max_retries=4,transport=httpx.MockTransport(handler))
    client.rate_limiter.interval=0
    try:
        with pytest.raises(IntegrationError) as caught:
            await client.request("POST","https://api.example.test/messages",json={"to":"123"},retry_safe=False)
        assert len(calls)==1
        assert caught.value.outcome_uncertain is True
        assert caught.value.code=="outcome_uncertain"
    finally:
        await client.close()

@pytest.mark.asyncio
async def test_safe_http_request_retries_transient_server_errors():
    import httpx
    from mcp_integrations.http.client import APIClient
    calls=[]
    async def handler(request):
        calls.append(request)
        if len(calls)<3: return httpx.Response(503,json={"error":"temporary"})
        return httpx.Response(200,json={"ok":True})
    client=APIClient(max_retries=3,transport=httpx.MockTransport(handler))
    client.rate_limiter.interval=0
    try:
        result=await client.request("GET","https://api.example.test/events",retry_safe=True)
        assert result=={"ok":True}
        assert len(calls)==3
    finally:
        await client.close()
