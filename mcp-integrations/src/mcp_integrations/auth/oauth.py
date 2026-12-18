from __future__ import annotations

import asyncio
import time

from ..http.client import APIClient
from ..models import IntegrationError
from .token_store import TokenStore


class GoogleOAuthTokenProvider:
    TOKEN_URL = "https://oauth2.googleapis.com/token"

    def __init__(self, client: APIClient, store: TokenStore | None = None):
        self.client = client
        self.store = store or TokenStore()
        self._token: str | None = None
        self._expires = 0.0
        self._lock = asyncio.Lock()

    @property
    def can_refresh(self) -> bool:
        return all(
            (
                self.store.get("GOOGLE_REFRESH_TOKEN"),
                self.store.get("GOOGLE_CLIENT_ID"),
                self.store.get("GOOGLE_CLIENT_SECRET"),
            )
        )

    def invalidate(self) -> None:
        self._token = None
        self._expires = 0.0

    async def access_token(self, *, force_refresh: bool = False) -> str:
        async with self._lock:
            if force_refresh:
                self.invalidate()
            else:
                if self._token and time.time() < self._expires - 60:
                    return self._token
                direct = self.store.get("GOOGLE_ACCESS_TOKEN")
                if direct:
                    return direct
            refresh = self.store.get("GOOGLE_REFRESH_TOKEN")
            cid = self.store.get("GOOGLE_CLIENT_ID")
            secret = self.store.get("GOOGLE_CLIENT_SECRET")
            if not all((refresh, cid, secret)):
                raise IntegrationError(
                    "Google Calendar OAuth is not configured", code="oauth_not_configured"
                )
            payload = await self.client.request(
                "POST",
                self.TOKEN_URL,
                data={
                    "client_id": cid,
                    "client_secret": secret,
                    "refresh_token": refresh,
                    "grant_type": "refresh_token",
                },
            )
            token = payload.get("access_token")
            if not token:
                raise IntegrationError(
                    "Google OAuth refresh returned no access token", code="oauth_refresh_failed"
                )
            self._token = str(token)
            self._expires = time.time() + int(payload.get("expires_in", 3600))
            return self._token
