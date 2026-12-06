from __future__ import annotations
import time
from urllib.parse import urlsplit
from ..models import IntegrationError

class CircuitBreaker:
    def __init__(self, failure_threshold:int=5, reset_seconds:float=30.0):
        self.failure_threshold=failure_threshold; self.reset_seconds=reset_seconds
        self._failures:dict[str,int]={}; self._opened:dict[str,float]={}
    def check(self,url:str):
        host=urlsplit(url).netloc.lower(); until=self._opened.get(host,0)
        if until>time.monotonic(): raise IntegrationError(f"Circuit breaker open for {host}",code="circuit_open",retryable=True)
        if until: self._opened.pop(host,None); self._failures[host]=0
    def success(self,url:str):
        host=urlsplit(url).netloc.lower(); self._failures[host]=0; self._opened.pop(host,None)
    def failure(self,url:str):
        host=urlsplit(url).netloc.lower(); count=self._failures.get(host,0)+1; self._failures[host]=count
        if count>=self.failure_threshold: self._opened[host]=time.monotonic()+self.reset_seconds
