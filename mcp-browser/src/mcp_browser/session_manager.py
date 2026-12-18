from __future__ import annotations
import asyncio, uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from playwright.async_api import Browser, BrowserContext, Page, Playwright, async_playwright
from .config import BrowserSettings
from .security import validate_url

@dataclass
class BrowserSession:
    context: BrowserContext
    page: Page

class BrowserSessionManager:
    def __init__(self, settings: BrowserSettings):
        self.settings=settings; self._playwright: Playwright | None=None; self._browser: Browser | None=None
        self._sessions: dict[str,BrowserSession]={}; self._lock=asyncio.Lock(); self._session_lock=asyncio.Lock()
    async def start(self):
        async with self._lock:
            if self._browser: return
            self._playwright=await async_playwright().start()
            self._browser=await self._playwright.chromium.launch(headless=self.settings.headless)
    async def _guard_request(self, route):
        url = route.request.url
        if url == "about:blank" and route.request.is_navigation_request():
            await route.continue_()
            return
        try:
            await asyncio.to_thread(
                validate_url, url, allow_private=self.settings.allow_private_networks
            )
        except Exception:
            await route.abort("blockedbyclient")
            return
        await route.continue_()
    async def create(self) -> tuple[str, BrowserSession]:
        await self.start(); assert self._browser
        async with self._session_lock:
            if len(self._sessions) >= self.settings.max_sessions:
                raise RuntimeError("Maximum number of browser sessions reached")
            context=await self._browser.new_context(accept_downloads=True, service_workers="block")
            await context.route("**/*", self._guard_request)
            page=await context.new_page(); page.set_default_timeout(self.settings.timeout_ms)
            sid=str(uuid.uuid4()); session=BrowserSession(context,page); self._sessions[sid]=session
            return sid,session
    async def get(self, session_id: str | None = None) -> tuple[str,BrowserSession]:
        if session_id and session_id in self._sessions: return session_id,self._sessions[session_id]
        if session_id: raise ValueError("Browser session not found")
        return await self.create()
    async def close_session(self, session_id: str):
        async with self._session_lock:
            session=self._sessions.pop(session_id,None)
        if session: await session.context.close()
    async def close(self):
        async with self._session_lock:
            sessions=list(self._sessions.values()); self._sessions.clear()
        for session in sessions: await session.context.close()
        if self._browser: await self._browser.close(); self._browser=None
        if self._playwright: await self._playwright.stop(); self._playwright=None
