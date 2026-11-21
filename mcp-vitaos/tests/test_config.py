from pathlib import Path

import pytest
from pydantic import ValidationError

from mcp_vitaos.config import Settings


def test_settings_requires_api_key_and_vault_root(monkeypatch: pytest.MonkeyPatch) -> None:
    # Clear any env vars that might be set
    monkeypatch.delenv("OBSIDIAN_API_KEY", raising=False)
    monkeypatch.delenv("VAULT_ROOT", raising=False)

    # Missing all required fields without env
    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=None)
    errors = exc_info.value.errors()
    missing_fields = {err["loc"][0] for err in errors if err["type"] == "missing"}
    assert "obsidian_api_key" in missing_fields
    assert "vault_root" in missing_fields


def test_settings_valid_explicit(tmp_path: Path) -> None:
    vault = tmp_path / "MyVault"
    settings = Settings(
        obsidian_api_key="secret-key",
        vault_root=vault,
        _env_file=None,
    )
    assert settings.obsidian_api_key == "secret-key"
    assert settings.vault_root == vault
    assert settings.staging_dir == vault / ".mcp_staging"
