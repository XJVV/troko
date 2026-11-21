class ObsidianAPIError(Exception):
    """Raised when an Obsidian Local REST API request fails."""

    def __init__(self, status_code: int, message: str, vault_path: str | None = None) -> None:
        self.status_code = status_code
        self.message = message
        self.vault_path = vault_path
        detail = f"Obsidian API Error {status_code}: {message}"
        if vault_path:
            detail += f" (path: {vault_path})"
        super().__init__(detail)


class VitaOSToolError(Exception):
    """Raised when domain logic inside a VitaOS tool encounters an error."""

    def __init__(self, tool_name: str, detail: str) -> None:
        self.tool_name = tool_name
        self.detail = detail
        super().__init__(f"VitaOS Tool Error [{tool_name}]: {detail}")
