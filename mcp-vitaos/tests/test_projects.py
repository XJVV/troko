from urllib.parse import quote

import httpx
import pytest
import respx

from mcp_vitaos.models.common import ObsidianAPIError
from mcp_vitaos.models.projects import ProjectNotFound, ProjectStatusInput
from mcp_vitaos.obsidian_client import ObsidianClient
from mcp_vitaos.tools.projects import get_project_status, list_projects


@pytest.mark.asyncio
async def test_get_project_status_success(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
) -> None:
    client, respx_mock = mock_client
    file_path = "03 Projects/Project - Huerto automático.md"
    quoted = quote(file_path, safe="/")

    content = """---
type: project
status: active
priority: low
life_area: Desarrollo profesional
---
# Huerto automático
## Resultado esperado
Construir un sistema de cultivo automatizado.
## Próximas acciones
- [x] Diseñar sistema de regado 📅 2026-08-24 ✅ 2026-09-06
- [ ] Construir el 1er prototipo 📅 2026-09-01
## Notas
Notas adicionales del proyecto.
## Evidencia
Evidencias recogidas.
"""

    respx_mock.get(f"/vault/{quoted}").mock(return_value=httpx.Response(200, text=content))

    inp = ProjectStatusInput(project_name="Huerto automático")
    status = await get_project_status(inp, client)

    assert status.name == "Huerto automático"
    assert status.path == file_path
    assert status.status == "active"
    assert status.priority == "low"
    assert status.life_area == "Desarrollo profesional"
    assert status.expected_result == "Construir un sistema de cultivo automatizado."
    assert status.notes == "Notas adicionales del proyecto."
    assert status.evidence == "Evidencias recogidas."
    assert len(status.tasks) == 2
    assert status.tasks[0].description == "Diseñar sistema de regado"
    assert status.tasks[0].done is True
    assert status.tasks[1].description == "Construir el 1er prototipo"
    assert status.tasks[1].done is False


@pytest.mark.asyncio
async def test_get_project_status_not_found(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
) -> None:
    client, respx_mock = mock_client
    file_path = "03 Projects/Project - Proyecto Desconocido.md"
    quoted = quote(file_path, safe="/")

    respx_mock.get(f"/vault/{quoted}").mock(return_value=httpx.Response(404, text="Not Found"))

    inp = ProjectStatusInput(project_name="Proyecto Desconocido")
    result = await get_project_status(inp, client)

    assert isinstance(result, ProjectNotFound)
    assert result.found is False
    assert result.project_name == "Proyecto Desconocido"
    assert result.message == "El proyecto no existe en la carpeta 03 Projects/"
    assert '"found": false' in result.model_dump_json(indent=2)


@pytest.mark.asyncio
async def test_get_project_status_other_errors_still_raise(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
) -> None:
    client, respx_mock = mock_client
    quoted = quote("03 Projects/Project - Huerto.md", safe="/")
    respx_mock.get(f"/vault/{quoted}").mock(return_value=httpx.Response(500, text="boom"))

    with pytest.raises(ObsidianAPIError) as exc_info:
        await get_project_status(ProjectStatusInput(project_name="Huerto"), client)

    assert exc_info.value.status_code == 500


@pytest.mark.asyncio
async def test_list_projects_returns_notes_and_folders(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
) -> None:
    client, respx_mock = mock_client
    respx_mock.get("/vault/03%20Projects/").mock(
        return_value=httpx.Response(
            200,
            json={"files": ["Project - Troko.md", "12 IoT Developer/", ".hidden.md"]},
        )
    )
    quoted_note = quote("03 Projects/Project - Troko.md", safe="/")
    respx_mock.get(f"/vault/{quoted_note}").mock(
        return_value=httpx.Response(
            200,
            text="---\ntype: project\nstatus: active\npriority: high\n---\n# Troko\n",
        )
    )

    result = await list_projects(client)
    assert result.count == 2
    by_name = {p.name: p for p in result.projects}
    assert by_name["Troko"].kind == "note"
    assert by_name["Troko"].status == "active"
    assert by_name["Troko"].priority == "high"
    assert by_name["12 IoT Developer"].kind == "folder"
