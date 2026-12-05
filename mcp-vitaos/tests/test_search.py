import httpx
import pytest
import respx

from mcp_vitaos.models.search import SearchInput
from mcp_vitaos.obsidian_client import ObsidianClient
from mcp_vitaos.tools.search import search_knowledge


@pytest.mark.asyncio
async def test_search_knowledge_maps_results(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
) -> None:
    client, respx_mock = mock_client

    api_response = [
        {
            "filename": "05 References/Reference - Documentación ESP32.md",
            "score": 0.88,
            "matches": [
                {
                    "context": "Pinout y características del microcontrolador ESP32-S3",
                    "match": {"start": 0, "end": 6},
                }
            ],
        },
        {
            "filename": "03 Projects/Project - Huerto automático.md",
            "score": 0.52,
            "excerpt": "Control de riego mediante ESP32 y sensores",
        },
        {
            "filename": "00 System/.obsidian/plugins/community-plugins.json",
            "score": 0.99,
            "excerpt": "private plugin settings",
        },
    ]

    respx_mock.post("/search/simple/").mock(return_value=httpx.Response(200, json=api_response))

    inp = SearchInput(query="ESP32", max_results=10)
    result = await search_knowledge(inp, client)

    assert result.query == "ESP32"
    assert result.total_count == 2
    assert len(result.matches) == 2

    assert result.matches[0].path == "05 References/Reference - Documentación ESP32.md"
    assert result.matches[0].title == "Reference - Documentación ESP32"
    assert result.matches[0].score == 0.88
    assert "Pinout y características" in result.matches[0].excerpt

    assert result.matches[1].path == "03 Projects/Project - Huerto automático.md"
    assert result.matches[1].title == "Project - Huerto automático"
    assert result.matches[1].score == 0.52
    assert "Control de riego" in result.matches[1].excerpt


@pytest.mark.asyncio
async def test_search_knowledge_respects_max_results(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
) -> None:
    client, respx_mock = mock_client

    api_response = [
        {"filename": f"04 Estudios/Note {i}.md", "score": 1.0, "excerpt": f"Text {i}"}
        for i in range(10)
    ]

    respx_mock.post("/search/simple/").mock(return_value=httpx.Response(200, json=api_response))

    inp = SearchInput(query="test", max_results=3)
    result = await search_knowledge(inp, client)

    assert result.total_count == 3
    assert len(result.matches) == 3


@pytest.mark.asyncio
async def test_search_knowledge_empty_query(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
) -> None:
    client, _ = mock_client

    inp = SearchInput(query="")
    result = await search_knowledge(inp, client)

    assert result.query == ""
    assert result.total_count == 0
    assert result.matches == []
