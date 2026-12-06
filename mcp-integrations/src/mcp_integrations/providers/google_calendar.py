from __future__ import annotations
from typing import Any
from ..auth.oauth import GoogleOAuthTokenProvider
from ..http.client import APIClient
from ..models import IntegrationError

class GoogleCalendarProvider:
    BASE="https://www.googleapis.com/calendar/v3"
    def __init__(self, client:APIClient|None=None): self.client=client or APIClient(); self.oauth=GoogleOAuthTokenProvider(self.client)
    async def initialize(self): await self.oauth.access_token()
    async def _request(self,method,path,*,retry_safe:bool|None=None,**kwargs):
        token=await self.oauth.access_token(); headers={"Authorization":f"Bearer {token}"}; headers.update(kwargs.pop("headers",{}))
        if retry_safe is None: retry_safe=method.upper()=="GET"
        return await self.client.request(method,self.BASE+path,headers=headers,retry_safe=retry_safe,**kwargs)
    async def health_check(self): return await self._request("GET","/users/me/calendarList",params={"maxResults":1})
    def list_capabilities(self): return ["calendar_list_calendars","calendar_list_events","calendar_get_event","calendar_check_availability","calendar_create_event","calendar_update_event","calendar_delete_event"]
    async def execute(self,capability:str,arguments:dict[str,Any])->dict[str,Any]:
        calendar=arguments.get("calendar_id","primary")
        if capability=="calendar_list_calendars": return await self._request("GET","/users/me/calendarList",params={"maxResults":min(int(arguments.get("max_results",100)),250)})
        if capability=="calendar_list_events":
            params={k:arguments[k] for k in ("timeMin","timeMax","q","pageToken","singleEvents","orderBy","timeZone") if k in arguments}
            params["maxResults"]=min(int(arguments.get("max_results",50)),2500)
            return await self._request("GET",f"/calendars/{calendar}/events",params=params)
        if capability=="calendar_get_event": return await self._request("GET",f"/calendars/{calendar}/events/{arguments['event_id']}")
        if capability=="calendar_check_availability":
            body={"timeMin":arguments["time_min"],"timeMax":arguments["time_max"],"items":[{"id":calendar}]}
            if arguments.get("time_zone"): body["timeZone"]=arguments["time_zone"]
            return await self._request("POST","/freeBusy",json=body,retry_safe=True)
        if capability=="calendar_create_event": return await self._request("POST",f"/calendars/{calendar}/events",json=arguments["event"])
        if capability=="calendar_update_event":
            headers={}
            if arguments.get("etag"): headers["If-Match"]=arguments["etag"]
            return await self._request("PATCH",f"/calendars/{calendar}/events/{arguments['event_id']}",json=arguments["event"],headers=headers)
        if capability=="calendar_delete_event":
            headers={}
            if arguments.get("etag"): headers["If-Match"]=arguments["etag"]
            return await self._request("DELETE",f"/calendars/{calendar}/events/{arguments['event_id']}",headers=headers)
        raise IntegrationError(f"Unknown Calendar capability: {capability}")
    async def close(self): await self.client.close()
