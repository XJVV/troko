from __future__ import annotations
import asyncio, time
from urllib.parse import urlsplit

class HostRateLimiter:
    """Conservative per-host pacing shared by requests through one provider client."""
    def __init__(self, requests_per_second: float = 5.0):
        if requests_per_second <= 0: raise ValueError("requests_per_second must be positive")
        self.interval=1.0/requests_per_second; self._last:dict[str,float]={}; self._locks:dict[str,asyncio.Lock]={}
    async def acquire(self,url:str):
        host=urlsplit(url).netloc.lower(); lock=self._locks.setdefault(host,asyncio.Lock())
        async with lock:
            now=time.monotonic(); wait=self.interval-(now-self._last.get(host,0.0))
            if wait>0: await asyncio.sleep(wait)
            self._last[host]=time.monotonic()
