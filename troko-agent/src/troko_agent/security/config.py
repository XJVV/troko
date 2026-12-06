"""Versioned local tool metadata and permission grants."""
from __future__ import annotations
import json
from pathlib import Path
from pydantic import BaseModel, ConfigDict, ValidationError
from .models import ToolSecurityMetadata

class SecurityConfig(BaseModel):
    model_config=ConfigDict(extra="forbid")
    version:int=1
    tools:dict[str,ToolSecurityMetadata]
    granted_permissions:frozenset[str]=frozenset()
    @classmethod
    def load(cls,path:Path|str, *, local_path:Path|str|None=None)->"SecurityConfig":
        try:
            value=cls.model_validate(json.loads(Path(path).read_text(encoding="utf-8")))
            if local_path is not None and Path(local_path).is_file():
                local=json.loads(Path(local_path).read_text(encoding="utf-8"))
                if not isinstance(local,dict) or set(local)-{"version","granted_permissions"}:
                    raise ValueError("security.local.json may only define version and granted_permissions")
                grants=local.get("granted_permissions",[])
                if local.get("version")!=1 or not isinstance(grants,list) or any(not isinstance(item,str) or not item.strip() for item in grants):
                    raise ValueError("Invalid security.local.json version or permission list")
                value.granted_permissions=frozenset(value.granted_permissions | frozenset(grants))
        except (OSError,json.JSONDecodeError,ValidationError) as exc:
            raise ValueError(f"Invalid local security metadata {path}: {exc}") from exc
        if value.version!=1: raise ValueError("Unsupported security metadata version")
        return value
    def for_tool(self,server:str,tool:str)->ToolSecurityMetadata|None:
        return self.tools.get(f"{server}.{tool}")
