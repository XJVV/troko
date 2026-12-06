from __future__ import annotations
import time
from ..http.client import APIClient
from ..models import IntegrationError
from .token_store import TokenStore

class GoogleOAuthTokenProvider:
    TOKEN_URL="https://oauth2.googleapis.com/token"
    def __init__(self, client:APIClient, store:TokenStore|None=None): self.client=client; self.store=store or TokenStore(); self._token=None; self._expires=0.0
    async def access_token(self)->str:
        direct=self.store.get("GOOGLE_ACCESS_TOKEN")
        if direct: return direct
        if self._token and time.time()<self._expires-60: return self._token
        refresh=self.store.get("GOOGLE_REFRESH_TOKEN"); cid=self.store.get("GOOGLE_CLIENT_ID"); secret=self.store.get("GOOGLE_CLIENT_SECRET")
        if not all((refresh,cid,secret)): raise IntegrationError("Google Calendar OAuth is not configured",code="oauth_not_configured")
        payload=await self.client.request("POST",self.TOKEN_URL,data={"client_id":cid,"client_secret":secret,"refresh_token":refresh,"grant_type":"refresh_token"})
        token=payload.get("access_token")
        if not token: raise IntegrationError("Google OAuth refresh returned no access token",code="oauth_refresh_failed")
        self._token=token; self._expires=time.time()+int(payload.get("expires_in",3600)); return token
