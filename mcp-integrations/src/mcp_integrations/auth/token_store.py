"""Environment-only token store. Tokens are not written to logs or model history."""
from __future__ import annotations
import os
class TokenStore:
    def get(self,name:str)->str|None: return os.environ.get(name)
    def set(self,name:str,value:str)->None:
        # Deliberately refuse persistence: deployment should inject rotated secrets via secret manager.
        raise RuntimeError("Persistent token writes are disabled; update the external secret store")
