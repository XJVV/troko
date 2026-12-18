import json
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
import respx

from mcp_vitaos.config import Settings
from mcp_vitaos.server import (
    app_lifespan,
    capture_inbox,
    discard_study_record,
    get_tasks_today,
    mcp,
    read_note,
)


@pytest.mark.asyncio
async def test_mcp_server_tools_registered() -> None:
    tools = await mcp.list_tools()
    tool_names = [tool.name for tool in tools]
    expected_tools = [
        "list_vault",
        "read_note",
        "capture_inbox",
        "get_tasks_today",
        "get_project_status",
        "search_knowledge",
        "start_study_session",
        "save_study_record",
        "confirm_study_record",
        "discard_study_record",
        "list_projects",
        "list_study_records",
        "create_inbox_report",
    ]
    for expected in expected_tools:
        assert expected in tool_names


@pytest.mark.asyncio
async def test_server_capture_inbox(
    monkeypatch: pytest.MonkeyPatch,
    sample_settings: Settings,
    base_url: str,
) -> None:
    monkeypatch.setattr("mcp_vitaos.server.get_settings", lambda: sample_settings)
    monkeypatch.setattr("mcp_vitaos.server._client", None)
    with respx.mock(base_url=base_url, assert_all_called=False) as respx_mock:
        quoted = quote("01 Inbox/Inbox - Server Test.md", safe="/")
        respx_mock.put(f"/vault/{quoted}").mock(return_value=httpx.Response(204))

        result_json = await capture_inbox(title="Server Test", body="Test from server")
        assert '"title": "Server Test"' in result_json
        assert '"status": "created"' in result_json


@pytest.mark.asyncio
async def test_server_discard_study_record(
    monkeypatch: pytest.MonkeyPatch,
    sample_settings: Settings,
    staging_dir: Path,
) -> None:
    monkeypatch.setattr("mcp_vitaos.server.get_settings", lambda: sample_settings)
    records_dir = staging_dir / "study_records"
    records_dir.mkdir(parents=True, exist_ok=True)
    draft_file = records_dir / "Record - Test.md"
    draft_file.write_text("dummy draft content", encoding="utf-8")
    assert draft_file.exists()

    result_json = await discard_study_record(staging_path=str(draft_file))
    assert '"status": "discarded"' in result_json
    assert not draft_file.exists()

    outside = sample_settings.vault_root / "outside.md"
    outside.write_text("keep me", encoding="utf-8")
    err_json = json.loads(await discard_study_record(staging_path=str(outside)))
    assert err_json["ok"] is False
    assert outside.read_text(encoding="utf-8") == "keep me"


@pytest.mark.asyncio
async def test_server_lifespan_obsidian_warning(
    base_url: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with respx.mock(base_url=base_url, assert_all_called=False) as respx_mock:
        respx_mock.get("/").mock(return_value=httpx.Response(503, text="Service Unavailable"))
        with caplog.at_level("WARNING", logger="mcp_vitaos"):
            async with app_lifespan(mcp):
                pass
        assert "Obsidian Local REST API is unreachable at startup" in caplog.text


@pytest.mark.asyncio
async def test_server_lifespan_obsidian_connected(
    base_url: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with respx.mock(base_url=base_url, assert_all_called=False) as respx_mock:
        respx_mock.get("/").mock(return_value=httpx.Response(200, json={"status": "OK"}))
        with caplog.at_level("WARNING", logger="mcp_vitaos"):
            async with app_lifespan(mcp):
                pass
        assert "Obsidian Local REST API is unreachable at startup" not in caplog.text


@pytest.mark.asyncio
async def test_server_read_note_and_actionable_obsidian_error(
    monkeypatch: pytest.MonkeyPatch,
    sample_settings: Settings,
    base_url: str,
) -> None:
    monkeypatch.setattr("mcp_vitaos.server.get_settings", lambda: sample_settings)
    monkeypatch.setattr("mcp_vitaos.server._client", None)
    with respx.mock(base_url=base_url, assert_all_called=False) as respx_mock:
        respx_mock.get("/vault/00%20System/Architecture.md").mock(
            return_value=httpx.Response(200, text="# Architecture")
        )
        respx_mock.post("/search/simple/").mock(
            side_effect=httpx.ConnectError("Connection refused")
        )
        for folder in ("03 Projects", "04 Estudios", "01 Inbox"):
            respx_mock.get(f"/vault/{quote(folder, safe='/')}/").mock(
                side_effect=httpx.ConnectError("Connection refused")
            )

        note_json = json.loads(await read_note(path="00 System/Architecture.md"))
        assert note_json["content"] == "# Architecture"

        respx_mock.get("/vault/Missing.md").mock(side_effect=httpx.ConnectError("refused"))
        err_json = json.loads(await read_note(path="Missing.md"))
        assert err_json["ok"] is False
        assert err_json["error_code"] == "obsidian_unreachable"
        assert "open_target" in err_json["hint"]

        tasks_json = json.loads(await get_tasks_today())
        assert tasks_json["total_count"] == 0
