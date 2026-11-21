from pathlib import Path
from typing import AsyncIterator

import pytest
import respx

from mcp_vitaos.config import Settings
from mcp_vitaos.obsidian_client import ObsidianClient


@pytest.fixture
def base_url() -> str:
    return "https://127.0.0.1:27124"


@pytest.fixture(autouse=True)
def set_test_env(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    temp_vault = tmp_path_factory.mktemp("vitaos_vault")
    monkeypatch.setenv("OBSIDIAN_API_KEY", "test-api-key")
    monkeypatch.setenv("VAULT_ROOT", str(temp_vault))


@pytest.fixture
def api_key() -> str:
    return "test-api-key"


@pytest.fixture
async def mock_client(
    base_url: str,
    api_key: str,
) -> AsyncIterator[tuple[ObsidianClient, respx.MockRouter]]:
    with respx.mock(base_url=base_url, assert_all_called=False) as respx_mock:
        client = ObsidianClient(base_url=base_url, api_key=api_key)
        yield client, respx_mock
        await client.close()


@pytest.fixture
def sample_settings(tmp_path: Path) -> Settings:
    vault_dir = tmp_path / "VitaOS"
    vault_dir.mkdir(parents=True, exist_ok=True)
    staging_dir = vault_dir / ".mcp_staging"
    return Settings(
        obsidian_api_key="test-api-key",
        obsidian_base_url="https://127.0.0.1:27124",
        vault_root=vault_dir,
        staging_dir=staging_dir,
    )


@pytest.fixture
def staging_dir(sample_settings: Settings) -> Path:
    assert sample_settings.staging_dir is not None
    sample_settings.staging_dir.mkdir(parents=True, exist_ok=True)
    return sample_settings.staging_dir
