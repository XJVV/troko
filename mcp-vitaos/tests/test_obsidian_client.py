import httpx
import pytest
import respx

from mcp_vitaos.models.common import ObsidianAPIError
from mcp_vitaos.obsidian_client import ObsidianClient, _tls_verify_for_url


def test_tls_verification_is_disabled_only_for_loopback_plugin_certificate() -> None:
    assert _tls_verify_for_url("https://127.0.0.1:27124") is False
    assert _tls_verify_for_url("https://localhost:27124") is False
    assert _tls_verify_for_url("https://obsidian.example.com:27124") is True
    with pytest.raises(ValueError, match="HTTPS URL"):
        _tls_verify_for_url("http://obsidian.example.com:27124")

@pytest.mark.asyncio
async def test_get_status_success(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
) -> None:
    client, respx_mock = mock_client
    respx_mock.get("/").mock(
        return_value=httpx.Response(200, json={"status": "OK", "authenticated": True})
    )

    status = await client.get_status()
    assert status["status"] == "OK"
    assert status["authenticated"] is True


@pytest.mark.asyncio
async def test_get_status_error(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
) -> None:
    client, respx_mock = mock_client
    respx_mock.get("/").mock(return_value=httpx.Response(500, text="Internal Server Error"))

    with pytest.raises(ObsidianAPIError) as exc_info:
        await client.get_status()
    assert exc_info.value.status_code == 500


@pytest.mark.asyncio
async def test_list_directory_dict_format(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
) -> None:
    client, respx_mock = mock_client
    respx_mock.get("/vault/01%20Inbox/").mock(
        return_value=httpx.Response(200, json={"files": ["Inbox - Test.md", "Subfolder/"]})
    )

    items = await client.list_directory("01 Inbox")
    assert len(items) == 2
    assert items[0] == {"name": "Inbox - Test.md", "type": "file"}
    assert items[1] == {"name": "Subfolder", "type": "folder"}


@pytest.mark.asyncio
async def test_search_jsonlogic(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
) -> None:
    client, respx_mock = mock_client
    respx_mock.post("/search/").mock(
        return_value=httpx.Response(200, json=[{"filename": "03 Projects/Project - Test.md"}])
    )

    res = await client.search_jsonlogic({"==": [{"var": "frontmatter.type"}, "project"]})
    assert len(res) == 1
    assert res[0]["filename"] == "03 Projects/Project - Test.md"


@pytest.mark.asyncio
async def test_client_context_manager(base_url: str, api_key: str) -> None:
    with respx.mock(base_url=base_url) as respx_mock:
        respx_mock.get("/").mock(return_value=httpx.Response(200, json={"status": "OK"}))
        async with ObsidianClient(base_url=base_url, api_key=api_key) as client:
            status = await client.get_status()
            assert status["status"] == "OK"



def test_quote_vault_path_rejects_traversal_and_hidden_components(
    base_url: str, api_key: str
) -> None:
    client = object.__new__(ObsidianClient)
    with pytest.raises(ValueError, match="cannot traverse"):
        client._quote_vault_path("03 Projects/../../secret.md")
    with pytest.raises(ValueError, match="hidden directories"):
        client._quote_vault_path("00 System/.obsidian/plugins/data.json")
    with pytest.raises(ValueError, match="hidden directories"):
        client._quote_vault_path(".mcp_staging/study_records/draft.md")


@pytest.mark.asyncio
async def test_patch_file_sends_headers_and_validates_inputs(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
) -> None:
    client, respx_mock = mock_client
    route = respx_mock.patch("/vault/03%20Projects/Project%20-%20Demo.md").mock(
        return_value=httpx.Response(200)
    )

    await client.patch_file(
        "03 Projects/Project - Demo.md",
        "- [ ] Nueva tarea",
        operation="append",
        target_type="heading",
        target="Próximas acciones",
    )
    assert route.called
    assert route.calls.last.request.headers["Operation"] == "append"
    assert route.calls.last.request.headers["Target-Type"] == "heading"
    assert route.calls.last.request.headers["Target"] == "Pr%C3%B3ximas acciones"

    with pytest.raises(ValueError, match="operation"):
        await client.patch_file("01 Inbox/a.md", "x", operation="delete")
    with pytest.raises(ValueError, match="target_type"):
        await client.patch_file("01 Inbox/a.md", "x", target_type="unknown")
