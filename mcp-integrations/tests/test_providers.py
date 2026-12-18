from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest

from mcp_integrations.http.client import APIClient
from mcp_integrations.models import IntegrationError
from mcp_integrations.providers.google_calendar import GoogleCalendarProvider
from mcp_integrations.providers.whatsapp import WhatsAppCloudProvider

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


@pytest.mark.asyncio
async def test_google_calendar_refreshes_expired_token_on_401(monkeypatch) -> None:
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "csecret")
    monkeypatch.setenv("GOOGLE_REFRESH_TOKEN", "refresh-tok")

    calls: list[tuple[str, str, str | None]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url), request.headers.get("Authorization")))
        if str(request.url) == "https://oauth2.googleapis.com/token":
            token_val = "tok-v2" if sum(1 for c in calls if "oauth2" in c[1]) > 1 else "tok-v1"
            return httpx.Response(200, json={"access_token": token_val, "expires_in": 3600})
        if request.headers.get("Authorization") == "Bearer tok-v1":
            return httpx.Response(401, json={"error": "expired"})
        return httpx.Response(200, json={"items": [{"id": "evt-1"}]})

    api = APIClient(max_retries=1, transport=httpx.MockTransport(handler))
    api.rate_limiter.interval = 0
    cal = GoogleCalendarProvider(client=api)
    try:
        res = await cal.execute(
            "calendar_list_events",
            {"calendar_id": "primary#work", "timeZone": "America/Santo_Domingo"},
        )
        assert res["items"][0]["id"] == "evt-1"
        cal_calls = [c for c in calls if "googleapis.com/calendar" in c[1]]
        assert len(cal_calls) == 2
        assert "primary%23work" in cal_calls[0][1]
        assert cal_calls[0][2] == "Bearer tok-v1"
        assert cal_calls[1][2] == "Bearer tok-v2"
    finally:
        await api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "expected_code"),
    [(403, "http_403"), (429, "http_429"), (500, "outcome_uncertain")],
)
async def test_google_calendar_http_error_mapping_and_event_validation(
    monkeypatch, status_code: int, expected_code: str
) -> None:
    monkeypatch.setenv("GOOGLE_ACCESS_TOKEN", "static-token")

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"error": "fail"})

    api = APIClient(max_retries=0, transport=httpx.MockTransport(handler))
    api.rate_limiter.interval = 0
    cal = GoogleCalendarProvider(client=api)
    try:
        with pytest.raises(IntegrationError, match="start"):
            await cal.execute("calendar_create_event", {"calendar_id": "primary", "event": {}})

        with pytest.raises(IntegrationError) as caught:
            await cal.execute(
                "calendar_create_event",
                {
                    "calendar_id": "primary",
                    "event": {
                        "summary": "Reunión",
                        "start": {"dateTime": "2026-12-18T10:00:00Z"},
                        "end": {"dateTime": "2026-12-18T11:00:00Z"},
                    },
                },
            )
        assert caught.value.code == expected_code
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_google_calendar_timeout_and_missing_credentials(monkeypatch) -> None:
    for var in ("GOOGLE_ACCESS_TOKEN", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN"):
        monkeypatch.delenv(var, raising=False)

    cal_no_creds = GoogleCalendarProvider()
    try:
        with pytest.raises(IntegrationError, match="OAuth is not configured"):
            await cal_no_creds.execute("calendar_list_calendars", {})
    finally:
        await cal_no_creds.client.close()

    monkeypatch.setenv("GOOGLE_ACCESS_TOKEN", "static-token")

    async def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    api = APIClient(max_retries=1, transport=httpx.MockTransport(timeout_handler))
    api.rate_limiter.interval = 0
    cal_timeout = GoogleCalendarProvider(client=api)
    try:
        with pytest.raises(IntegrationError) as caught:
            await cal_timeout.execute("calendar_list_calendars", {})
        assert caught.value.code in {"network_error", "http_408"}
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_whatsapp_templates_media_and_missing_config(monkeypatch) -> None:
    for var in ("WHATSAPP_ACCESS_TOKEN", "WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_GRAPH_VERSION"):
        monkeypatch.delenv(var, raising=False)
    unconfigured = WhatsAppCloudProvider()
    with pytest.raises(IntegrationError, match="not configured"):
        await unconfigured.execute("whatsapp_send_text", {"to": "18095551234", "text": "Hola"})

    monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN", "test-token")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "123456")
    monkeypatch.setenv("WHATSAPP_GRAPH_VERSION", "v29.0")
    monkeypatch.setenv("WHATSAPP_BUSINESS_ACCOUNT_ID", "998877")

    wa = WhatsAppCloudProvider()
    wa.client.request = AsyncMock(return_value={"data": [{"name": "recordatorio"}]})
    tpl = await wa.execute(
        "whatsapp_send_template",
        {"to": "18095551234", "template_name": "recordatorio", "language": "es"},
    )
    assert "data" in tpl
    listed = await wa.execute("whatsapp_list_templates", {})
    assert listed["data"][0]["name"] == "recordatorio"

    with pytest.raises(IntegrationError, match="HTTPS"):
        await wa.execute(
            "whatsapp_send_media",
            {
                "to": "18095551234",
                "media_type": "document",
                "media_url": "http://insecure.example.com/a.pdf",
            },
        )
