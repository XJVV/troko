from __future__ import annotations
import json, os
from pathlib import Path
from pydantic import BaseModel, Field

class BrowserSettings(BaseModel):
    headless: bool = True
    timeout_ms: int = Field(default=20_000, ge=1000, le=120_000)
    max_sessions: int = Field(default=5, ge=1, le=20)
    max_download_bytes: int = Field(default=20_000_000, ge=1, le=100_000_000)
    download_dir: Path = Path("~/.local/share/troko/browser-downloads")
    allow_private_networks: bool = False

def load_settings(path: str | Path | None = None) -> BrowserSettings:
    target=Path(path or os.environ.get("TROKO_BROWSER_CONFIG", "browser.json"))
    if not target.exists(): return BrowserSettings()
    raw=json.loads(target.read_text(encoding="utf-8"))
    return BrowserSettings.model_validate(raw.get("browser", raw))
