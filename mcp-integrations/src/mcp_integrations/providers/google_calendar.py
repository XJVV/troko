from __future__ import annotations

from typing import Any
from urllib.parse import quote

from ..auth.oauth import GoogleOAuthTokenProvider
from ..http.client import APIClient
from ..models import IntegrationError


def _seg(value: str, label: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned or any(ord(c) < 32 for c in cleaned):
        raise IntegrationError(f"Invalid Google Calendar {label}", code="invalid_argument")
    return quote(cleaned, safe="")


class GoogleCalendarProvider:
    BASE = "https://www.googleapis.com/calendar/v3"

    def __init__(self, client: APIClient | None = None):
        self.client = client or APIClient()
        self.oauth = GoogleOAuthTokenProvider(self.client)

    async def initialize(self):
        await self.oauth.access_token()

    async def _request(self, method: str, path: str, *, retry_safe: bool | None = None, **kwargs):
        if retry_safe is None:
            retry_safe = method.upper() == "GET"
        extra_headers = dict(kwargs.pop("headers", {}))
        token = await self.oauth.access_token()
        headers = {"Authorization": f"Bearer {token}", **extra_headers}
        try:
            return await self.client.request(
                method, self.BASE + path, headers=headers, retry_safe=retry_safe, **kwargs
            )
        except IntegrationError as exc:
            if exc.code == "http_401" and self.oauth.can_refresh:
                token = await self.oauth.access_token(force_refresh=True)
                headers = {"Authorization": f"Bearer {token}", **extra_headers}
                return await self.client.request(
                    method, self.BASE + path, headers=headers, retry_safe=retry_safe, **kwargs
                )
            raise

    async def health_check(self):
        return await self._request("GET", "/users/me/calendarList", params={"maxResults": 1})

    def list_capabilities(self):
        return [
            "calendar_list_calendars",
            "calendar_list_events",
            "calendar_get_event",
            "calendar_check_availability",
            "calendar_create_event",
            "calendar_update_event",
            "calendar_delete_event",
        ]

    async def execute(self, capability: str, arguments: dict[str, Any]) -> dict[str, Any]:
        calendar = str(arguments.get("calendar_id", "primary"))
        cal_seg = _seg(calendar, "calendar_id")
        if capability == "calendar_list_calendars":
            return await self._request(
                "GET",
                "/users/me/calendarList",
                params={"maxResults": min(max(1, int(arguments.get("max_results", 100))), 250)},
            )
        if capability == "calendar_list_events":
            params: dict[str, Any] = {
                k: arguments[k]
                for k in ("timeMin", "timeMax", "q", "pageToken", "singleEvents", "orderBy", "timeZone")
                if k in arguments and arguments[k] is not None
            }
            params["maxResults"] = min(max(1, int(arguments.get("max_results", 50))), 2500)
            return await self._request("GET", f"/calendars/{cal_seg}/events", params=params)
        if capability == "calendar_get_event":
            ev_seg = _seg(str(arguments.get("event_id", "")), "event_id")
            return await self._request("GET", f"/calendars/{cal_seg}/events/{ev_seg}")
        if capability == "calendar_check_availability":
            body: dict[str, Any] = {
                "timeMin": arguments["time_min"],
                "timeMax": arguments["time_max"],
                "items": [{"id": calendar}],
            }
            if arguments.get("time_zone"):
                body["timeZone"] = arguments["time_zone"]
            return await self._request("POST", "/freeBusy", json=body, retry_safe=True)
        if capability == "calendar_create_event":
            event = arguments.get("event")
            if not isinstance(event, dict) or not (event.get("start") and event.get("end")):
                raise IntegrationError(
                    "Calendar event must be an object with 'start' and 'end'",
                    code="invalid_event",
                )
            return await self._request("POST", f"/calendars/{cal_seg}/events", json=event)
        if capability == "calendar_update_event":
            ev_seg = _seg(str(arguments.get("event_id", "")), "event_id")
            event = arguments.get("event")
            if not isinstance(event, dict) or not event:
                raise IntegrationError("Calendar event update payload cannot be empty", code="invalid_event")
            headers = {}
            if arguments.get("etag"):
                headers["If-Match"] = str(arguments["etag"])
            return await self._request(
                "PATCH", f"/calendars/{cal_seg}/events/{ev_seg}", json=event, headers=headers
            )
        if capability == "calendar_delete_event":
            ev_seg = _seg(str(arguments.get("event_id", "")), "event_id")
            headers = {}
            if arguments.get("etag"):
                headers["If-Match"] = str(arguments["etag"])
            return await self._request(
                "DELETE", f"/calendars/{cal_seg}/events/{ev_seg}", headers=headers
            )
        raise IntegrationError(f"Unknown Calendar capability: {capability}")

    async def close(self):
        await self.client.close()
