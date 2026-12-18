from ipaddress import ip_address
from pathlib import PurePosixPath
from types import TracebackType
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from mcp_vitaos.models.common import ObsidianAPIError


def _tls_verify_for_url(base_url: str) -> bool:
    """Allow the plugin's self-signed certificate only on loopback; verify remote TLS."""
    parsed = urlsplit(base_url)
    if parsed.scheme.casefold() != "https" or not parsed.hostname:
        raise ValueError("OBSIDIAN_BASE_URL must be an HTTPS URL with a hostname.")
    host = parsed.hostname.casefold()
    try:
        loopback = ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    return not loopback


class ObsidianClient:
    """Async HTTP client for Obsidian Local REST API."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        headers = {
            "Authorization": f"Bearer {api_key}",
        }
        if client is not None:
            self._client = client
        else:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                headers=headers,
                verify=_tls_verify_for_url(self.base_url),
                timeout=15.0,
            )

    def _quote_vault_path(self, vault_path: str) -> str:
        raw = vault_path.strip().replace("\\", "/")
        clean = raw.strip("/")
        parts = PurePosixPath(clean).parts if clean else ()
        if any(part == ".." or part.startswith(".") for part in parts):
            raise ValueError("Vault paths cannot traverse or access hidden directories.")
        if any(ord(char) < 32 or ord(char) == 127 for char in raw):
            raise ValueError("Vault paths cannot contain control characters.")
        return quote(clean, safe="/")

    async def get_status(self) -> dict[str, Any]:
        """Check API status (GET /)."""
        try:
            response = await self._client.get("/")
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            raise ObsidianAPIError(
                status_code=e.response.status_code,
                message=e.response.text or str(e),
            ) from e
        except httpx.RequestError as e:
            raise ObsidianAPIError(
                status_code=0,
                message=f"Connection to Obsidian failed: {e}",
            ) from e

    async def read_file(self, vault_path: str) -> str:
        """Read a file's raw markdown content (GET /vault/{path})."""
        quoted = self._quote_vault_path(vault_path)
        try:
            response = await self._client.get(f"/vault/{quoted}")
            response.raise_for_status()
            return response.text
        except httpx.HTTPStatusError as e:
            raise ObsidianAPIError(
                status_code=e.response.status_code,
                message=e.response.text or str(e),
                vault_path=vault_path,
            ) from e
        except httpx.RequestError as e:
            raise ObsidianAPIError(
                status_code=0,
                message=f"Request failed: {e}",
                vault_path=vault_path,
            ) from e

    async def create_file(self, vault_path: str, content: str) -> None:
        """Create or overwrite a file in the vault (PUT /vault/{path})."""
        quoted = self._quote_vault_path(vault_path)
        try:
            response = await self._client.put(
                f"/vault/{quoted}",
                content=content.encode("utf-8"),
                headers={"Content-Type": "text/markdown"},
            )
            if response.status_code == 409:
                raise ObsidianAPIError(
                    status_code=409,
                    message=f"File already exists: {vault_path}",
                    vault_path=vault_path,
                )
            response.raise_for_status()
        except httpx.HTTPStatusError as e:
            raise ObsidianAPIError(
                status_code=e.response.status_code,
                message=e.response.text or str(e),
                vault_path=vault_path,
            ) from e
        except httpx.RequestError as e:
            raise ObsidianAPIError(
                status_code=0,
                message=f"Request failed: {e}",
                vault_path=vault_path,
            ) from e

    async def patch_file(
        self,
        vault_path: str,
        content: str,
        *,
        operation: str = "replace",
        target_type: str = "heading",
        target: str = "",
    ) -> None:
        """Patch an existing note section in the vault (PATCH /vault/{path})."""
        if operation not in ("append", "prepend", "replace"):
            raise ValueError(f"Unsupported patch operation: {operation!r}")
        if target_type not in ("heading", "block", "frontmatter"):
            raise ValueError(f"Unsupported patch target_type: {target_type!r}")
        quoted = self._quote_vault_path(vault_path)
        encoded_target = target if target.isascii() else quote(target, safe=" ")
        headers = {
            "Operation": operation,
            "Target-Type": target_type,
            "Target": encoded_target,
            "Content-Type": "text/markdown",
        }
        try:
            response = await self._client.patch(
                f"/vault/{quoted}",
                content=content.encode("utf-8"),
                headers=headers,
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as e:
            raise ObsidianAPIError(
                status_code=e.response.status_code,
                message=e.response.text or str(e),
                vault_path=vault_path,
            ) from e
        except httpx.RequestError as e:
            raise ObsidianAPIError(
                status_code=0,
                message=f"Request failed: {e}",
                vault_path=vault_path,
            ) from e

    async def list_directory(self, vault_path: str = "") -> list[dict[str, Any]]:
        """List contents of a directory in the vault (GET /vault/{path}/)."""
        quoted = self._quote_vault_path(vault_path)
        url_path = f"/vault/{quoted}/" if quoted else "/vault/"
        try:
            response = await self._client.get(
                url_path,
                headers={"Accept": "application/vnd.olra.v1+json"},
            )
            response.raise_for_status()
            data = response.json()
            if isinstance(data, list):
                return data
            if isinstance(data, dict) and "files" in data:
                return [
                    {
                        "name": f.rstrip("/"),
                        "type": "folder" if f.endswith("/") else "file",
                    }
                    for f in data["files"]
                ]
            return []
        except httpx.HTTPStatusError as e:
            raise ObsidianAPIError(
                status_code=e.response.status_code,
                message=e.response.text or str(e),
                vault_path=vault_path,
            ) from e
        except httpx.RequestError as e:
            raise ObsidianAPIError(
                status_code=0,
                message=f"Request failed: {e}",
                vault_path=vault_path,
            ) from e

    async def search_text(self, query: str) -> list[dict[str, Any]]:
        """Perform simple full-text search (POST /search/simple/)."""
        try:
            response = await self._client.post("/search/simple/", params={"query": query})
            response.raise_for_status()
            data = response.json()
            if isinstance(data, list):
                return data
            return []
        except httpx.HTTPStatusError as e:
            raise ObsidianAPIError(
                status_code=e.response.status_code,
                message=e.response.text or str(e),
            ) from e
        except httpx.RequestError as e:
            raise ObsidianAPIError(
                status_code=0,
                message=f"Request failed: {e}",
            ) from e

    async def search_jsonlogic(self, logic: dict[str, Any]) -> list[dict[str, Any]]:
        """Perform structured search using JsonLogic (POST /search/)."""
        try:
            response = await self._client.post(
                "/search/",
                json=logic,
                headers={"Content-Type": "application/vnd.olra.v1+json"},
            )
            response.raise_for_status()
            data = response.json()
            if isinstance(data, list):
                return data
            return []
        except httpx.HTTPStatusError as e:
            raise ObsidianAPIError(
                status_code=e.response.status_code,
                message=e.response.text or str(e),
            ) from e
        except httpx.RequestError as e:
            raise ObsidianAPIError(
                status_code=0,
                message=f"Request failed: {e}",
            ) from e

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()

    async def __aenter__(self) -> "ObsidianClient":
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.close()
