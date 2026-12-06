from __future__ import annotations
import asyncio, random
from typing import Any
import httpx
from ..models import IntegrationError
from .circuit_breaker import CircuitBreaker
from .rate_limit import HostRateLimiter
from .retry import RetryPolicy

class APIClient:
    def __init__(self, *, timeout: float = 20.0, max_retries: int = 3, transport: httpx.AsyncBaseTransport | None = None):
        self.timeout=timeout; self.retry=RetryPolicy(attempts=max_retries+1)
        self.client=httpx.AsyncClient(timeout=httpx.Timeout(timeout), follow_redirects=False, transport=transport)
        self.rate_limiter=HostRateLimiter(); self.circuit_breaker=CircuitBreaker()
    async def request(self, method: str, url: str, *, headers=None, params=None, json=None, data=None, retry_safe: bool = False) -> dict[str,Any]:
        self.circuit_breaker.check(url)
        attempts = self.retry.attempts if retry_safe else 1
        for attempt in range(attempts):
            await self.rate_limiter.acquire(url)
            try:
                response=await self.client.request(method,url,headers=headers,params=params,json=json,data=data)
                if response.status_code==429 or response.status_code>=500:
                    self.circuit_breaker.failure(url)
                    if retry_safe and attempt+1<attempts:
                        retry_after=response.headers.get("Retry-After")
                        delay=min(float(retry_after),30) if retry_after and retry_after.isdigit() else self.retry.delay(attempt)+random.random()
                        await asyncio.sleep(delay); continue
                if response.status_code>=400:
                    detail=response.text[:1000]
                    uncertain = (not retry_safe and response.status_code >= 500)
                    raise IntegrationError(f"Provider returned HTTP {response.status_code}: {detail}",code="outcome_uncertain" if uncertain else f"http_{response.status_code}",retryable=retry_safe and (response.status_code==429 or response.status_code>=500),outcome_uncertain=uncertain)
                self.circuit_breaker.success(url)
                if not response.content: return {}
                try: return response.json()
                except ValueError: return {"text":response.text[:4000]}
            except (httpx.TimeoutException,httpx.TransportError) as exc:
                self.circuit_breaker.failure(url)
                if attempt+1>=attempts:
                    uncertain = not retry_safe
                    raise IntegrationError(f"Provider network failure: {type(exc).__name__}",code="outcome_uncertain" if uncertain else "network_error",retryable=retry_safe,outcome_uncertain=uncertain) from exc
                await asyncio.sleep(self.retry.delay(attempt))
        raise IntegrationError("Provider request exhausted retries")
    async def close(self): await self.client.aclose()
