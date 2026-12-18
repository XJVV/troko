from datetime import date
from urllib.parse import quote

import httpx
import pytest
import respx

from mcp_vitaos.models.common import ObsidianAPIError
from mcp_vitaos.models.inbox import InboxCaptureInput, InboxReportInput
from mcp_vitaos.obsidian_client import ObsidianClient
from mcp_vitaos.tools.inbox import capture_inbox, create_inbox_report


@pytest.mark.asyncio
async def test_capture_inbox_creates_file_correctly(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
) -> None:
    client, respx_mock = mock_client
    today = date.today().isoformat()
    expected_path = "01 Inbox/Inbox - Aprender Rust.md"
    quoted_path = quote(expected_path, safe="/")

    route = respx_mock.put(f"/vault/{quoted_path}").mock(return_value=httpx.Response(204))

    inp = InboxCaptureInput(
        title="Aprender Rust",
        body="Vi un tutorial interesante sobre Rust.",
        context="Recomendado por un colega.",
    )

    result = await capture_inbox(inp, client)

    assert result.status == "created"
    assert result.path == expected_path
    assert result.title == "Aprender Rust"
    assert result.captured_date == today
    assert route.called

    sent_content = route.calls.last.request.content.decode("utf-8")
    assert "type: inbox" in sent_content
    assert "status: raw" in sent_content
    assert f"captured: '{today}'" in sent_content or f"captured: {today}" in sent_content
    assert "# Aprender Rust" in sent_content
    assert "## Entrada\nVi un tutorial interesante sobre Rust." in sent_content
    assert "## Contexto\nRecomendado por un colega." in sent_content
    assert "## Procesamiento" in sent_content


@pytest.mark.asyncio
async def test_capture_inbox_sanitizes_filename(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
) -> None:
    client, respx_mock = mock_client
    expected_path = "01 Inbox/Inbox - Aprender C++ & Rust.md"
    quoted_path = quote(expected_path, safe="/")

    route = respx_mock.put(f"/vault/{quoted_path}").mock(return_value=httpx.Response(204))

    inp = InboxCaptureInput(
        title="¿Aprender / C++ & Rust?:",
        body="Prueba con caracteres especiales.",
    )

    result = await capture_inbox(inp, client)

    assert result.path == expected_path
    assert result.title == "¿Aprender / C++ & Rust?:"
    assert route.called


@pytest.mark.asyncio
async def test_capture_inbox_propagates_409_already_exists(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
) -> None:
    client, respx_mock = mock_client
    expected_path = "01 Inbox/Inbox - Repetido.md"
    quoted_path = quote(expected_path, safe="/")

    respx_mock.put(f"/vault/{quoted_path}").mock(
        return_value=httpx.Response(409, text="File already exists")
    )

    inp = InboxCaptureInput(title="Repetido")

    with pytest.raises(ObsidianAPIError) as exc_info:
        await capture_inbox(inp, client)

    assert exc_info.value.status_code == 409
    assert "File already exists" in str(exc_info.value)


@pytest.mark.asyncio
async def test_create_inbox_report_avoids_409_collision(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
) -> None:
    client, respx_mock = mock_client
    today = date.today().isoformat()
    first = quote("01 Inbox/Inbox - Reporte Mensual.md", safe="/")
    second = quote(f"01 Inbox/Inbox - Reporte Mensual {today}.md", safe="/")

    respx_mock.put(f"/vault/{first}").mock(return_value=httpx.Response(409, text="Exists"))
    second_route = respx_mock.put(f"/vault/{second}").mock(return_value=httpx.Response(204))

    res = await create_inbox_report(
        InboxReportInput(title="Reporte Mensual", content="## Resumen\nTodo OK."),
        client,
    )
    assert res.status == "created"
    assert res.path == f"01 Inbox/Inbox - Reporte Mensual {today}.md"
    assert second_route.called
