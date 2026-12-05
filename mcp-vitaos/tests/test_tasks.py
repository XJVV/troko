from datetime import date, timedelta
from urllib.parse import quote

import httpx
import pytest
import respx

from mcp_vitaos.obsidian_client import ObsidianClient
from mcp_vitaos.tools.tasks import get_tasks_today
from mcp_vitaos.utils.tasks_parser import extract_tasks_from_markdown, parse_task_line


def test_parse_task_line_full_metadata() -> None:
    line = "- [x] Diseñar sistema de regado 📅 2026-08-24 🛫 2026-08-20 ✅ 2026-09-06 ⏫"
    task = parse_task_line(line, source_file="03 Projects/Project - Huerto.md")

    assert task is not None
    assert task.description == "Diseñar sistema de regado"
    assert task.done is True
    assert task.due_date == "2026-08-24"
    assert task.scheduled_date == "2026-08-20"
    assert task.done_date == "2026-09-06"
    assert task.priority == "⏫"
    assert task.source_title == "Huerto"
    assert task.source_file == "03 Projects/Project - Huerto.md"


def test_parse_task_line_non_task() -> None:
    assert parse_task_line("## Próximas acciones") is None
    assert parse_task_line("- Item normal de lista sin checkbox") is None
    assert parse_task_line("Texto plano") is None


def test_extract_tasks_from_markdown() -> None:
    content = """# Huerto automatizado
## Próximas acciones
- [ ] Comprar sensores 📅 2026-12-01
- [x] Diseñar circuito ✅ 2026-11-15
- Nota que no es tarea
"""
    tasks = extract_tasks_from_markdown(content, source_file="03 Projects/Project - Huerto.md")
    assert len(tasks) == 2
    assert tasks[0].description == "Comprar sensores"
    assert tasks[0].done is False
    assert tasks[0].source_title == "Huerto automatizado"
    assert tasks[1].description == "Diseñar circuito"
    assert tasks[1].done is True


@pytest.mark.asyncio
async def test_get_tasks_today_filters_correctly(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
) -> None:
    client, respx_mock = mock_client
    today = date.today().isoformat()
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    future = (date.today() + timedelta(days=5)).isoformat()

    file_path = "03 Projects/Project - Test.md"
    quoted = quote(file_path, safe="/")

    # Mock search returning candidate file
    respx_mock.post("/search/simple/").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"filename": file_path},
                {"filename": ".obsidian/plugins/private.md"},
                {"filename": "03 Projects/../../secret.md"},
            ],
        )
    )

    note_content = f"""# Test Project
## Próximas acciones
- [ ] Tarea para hoy 📅 {today}
- [ ] Tarea programada en el pasado 🛫 {yesterday}
- [ ] Tarea futura 📅 {future}
- [x] Tarea hecha hoy 📅 {today} ✅ {today}
- [ ] Tarea futura programada 🛫 {future}
"""
    respx_mock.get(f"/vault/{quoted}").mock(return_value=httpx.Response(200, text=note_content))

    result = await get_tasks_today(client)

    assert result.date == today
    assert result.total_count == 2
    descriptions = [t.description for t in result.tasks]
    assert "Tarea para hoy" in descriptions
    assert "Tarea programada en el pasado" in descriptions
    assert "Tarea futura" not in descriptions
    assert "Tarea hecha hoy" not in descriptions
    assert "Tarea futura programada" not in descriptions


@pytest.mark.asyncio
async def test_get_tasks_today_fallback_to_folders(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
) -> None:
    client, respx_mock = mock_client
    today = date.today().isoformat()

    # Search fails
    respx_mock.post("/search/simple/").mock(return_value=httpx.Response(500, text="Search error"))

    # Directory listing succeeds
    respx_mock.get("/vault/03%20Projects/").mock(
        return_value=httpx.Response(200, json={"files": ["Project - Huerto.md"]})
    )
    respx_mock.get("/vault/04%20Estudios/").mock(
        return_value=httpx.Response(200, json={"files": []})
    )
    respx_mock.get("/vault/01%20Inbox/").mock(return_value=httpx.Response(200, json={"files": []}))

    quoted = quote("03 Projects/Project - Huerto.md", safe="/")
    note_content = f"# Huerto\n- [ ] Regar plantas 📅 {today}"
    respx_mock.get(f"/vault/{quoted}").mock(return_value=httpx.Response(200, text=note_content))

    result = await get_tasks_today(client)
    assert result.total_count == 1
    assert result.tasks[0].description == "Regar plantas"
