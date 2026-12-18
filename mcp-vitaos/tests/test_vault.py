from urllib.parse import quote

import httpx
import pytest
import respx

from mcp_vitaos.models.common import VitaOSToolError
from mcp_vitaos.models.vault import ReadNoteInput, VaultListInput
from mcp_vitaos.obsidian_client import ObsidianClient
from mcp_vitaos.tools.vault import list_vault, read_note


@pytest.mark.asyncio
async def test_list_vault_walks_tree_and_skips_hidden(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
) -> None:
    client, respx_mock = mock_client
    respx_mock.get("/vault/").mock(
        return_value=httpx.Response(
            200,
            json={"files": [".obsidian/", "Home.md", "00 System/", "05 References/"]},
        )
    )
    respx_mock.get("/vault/00%20System/").mock(
        return_value=httpx.Response(
            200,
            json={"files": ["Architecture.md", "VitaOS Config.md", "VitaOS.md"]},
        )
    )
    respx_mock.get("/vault/05%20References/").mock(
        return_value=httpx.Response(200, json={"files": ["Ref.md"]})
    )

    result = await list_vault(VaultListInput(path="", depth=2), client)
    paths = [e.path for e in result.entries]

    assert "00 System" in paths
    assert "00 System/Architecture.md" in paths
    assert "00 System/VitaOS Config.md" in paths
    assert "05 References/Ref.md" in paths
    assert "Home.md" in paths
    assert all(".obsidian" not in p for p in paths)


@pytest.mark.asyncio
async def test_read_note_exact_and_case_insensitive_shorthand_resolution(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
) -> None:
    client, respx_mock = mock_client
    respx_mock.get("/vault/VitaOS%20config.md").mock(return_value=httpx.Response(404))
    respx_mock.get("/vault/").mock(
        return_value=httpx.Response(200, json={"files": ["00 System/", "Home.md"]})
    )
    respx_mock.get("/vault/00%20System/").mock(
        return_value=httpx.Response(200, json={"files": ["Architecture.md", "VitaOS Config.md"]})
    )
    for folder in ("01 Inbox", "02 Direction", "03 Projects", "05 References"):
        respx_mock.get(f"/vault/{quote(folder, safe='/')}/").mock(
            return_value=httpx.Response(200, json={"files": []})
        )
    respx_mock.get("/vault/00%20System/VitaOS%20Config.md").mock(
        return_value=httpx.Response(200, text="---\ncurrent_period: C1\n---\n# Config")
    )

    res = await read_note(ReadNoteInput(path="VitaOS config.md"), client)
    assert res.path == "00 System/VitaOS Config.md"
    assert "current_period: C1" in res.content
    assert res.truncated is False


@pytest.mark.asyncio
async def test_read_note_truncates_and_blocks_traversal_and_binaries(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
) -> None:
    client, respx_mock = mock_client
    respx_mock.get("/vault/Home.md").mock(
        return_value=httpx.Response(200, text="A" * 250 + "B" * 50)
    )

    res = await read_note(ReadNoteInput(path="Home.md", max_chars=200, offset=0), client)
    assert res.truncated is True
    assert res.returned_chars == 200
    assert res.next_offset == 200

    with pytest.raises(VitaOSToolError, match="Invalid vault path"):
        await read_note(ReadNoteInput(path="../secret.md"), client)

    with pytest.raises(VitaOSToolError, match="hidden vault path"):
        await read_note(ReadNoteInput(path="Projects/.mcp_staging/secret.md"), client)

    with pytest.raises(VitaOSToolError, match="hidden vault path"):
        await read_note(ReadNoteInput(path="00 System/.obsidian/plugins/data.json"), client)

    with pytest.raises(VitaOSToolError, match="binary"):
        await read_note(ReadNoteInput(path="E.T.pdf"), client)


@pytest.mark.asyncio
async def test_read_note_recursive_nested_study_folder_resolution(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
) -> None:
    client, respx_mock = mock_client
    respx_mock.get("/vault/Algebras.md").mock(return_value=httpx.Response(404))
    respx_mock.get("/vault/").mock(
        return_value=httpx.Response(200, json={"files": ["00 System/", "04 Estudios/"]})
    )
    for folder in ("00 System", "01 Inbox", "02 Direction", "03 Projects", "05 References"):
        respx_mock.get(f"/vault/{quote(folder, safe='/')}/").mock(
            return_value=httpx.Response(200, json={"files": []})
        )
    respx_mock.get("/vault/04%20Estudios/").mock(
        return_value=httpx.Response(200, json={"files": ["Cursos/"]})
    )
    respx_mock.get("/vault/04%20Estudios/Cursos/").mock(
        return_value=httpx.Response(200, json={"files": ["Algebras.md"]})
    )
    for folder in ("06 Evidence", "07 Reviews", "99 Templates"):
        respx_mock.get(f"/vault/{quote(folder, safe='/')}/").mock(
            return_value=httpx.Response(404)
        )
    respx_mock.get("/vault/04%20Estudios/Cursos/Algebras.md").mock(
        return_value=httpx.Response(200, text="# Álgebras")
    )

    res = await read_note(ReadNoteInput(path="Algebras.md"), client)
    assert res.path == "04 Estudios/Cursos/Algebras.md"
    assert "Álgebras" in res.content
