import json
from collections.abc import Callable
from pathlib import Path

import pytest

import mcp_pc_control.server as server
from mcp_pc_control.config import AppSpec, ConfigError, PathsPolicy
from mcp_pc_control.organize import Organizer
from mcp_pc_control.policy import PathPolicy


@pytest.fixture()
def runtime(
    monkeypatch: pytest.MonkeyPatch, policy: PathPolicy, tmp_path: Path, downloads: Path
) -> server.Runtime:
    rt = server.Runtime(
        policy=policy,
        organizer=Organizer(policy, tmp_path / "staging", tmp_path / "history"),
        apps={"obsidian": AppSpec(command=["obsidian"])},
    )
    monkeypatch.setattr(server, "_runtime", rt)
    return rt


@pytest.mark.asyncio
async def test_all_tools_are_registered() -> None:
    names = {tool.name for tool in await server.mcp.list_tools()}

    assert names == {
        "open_app",
        "list_dir",
        "find_files",
        "propose_organize",
        "apply_organize",
        "discard_organize",
        "undo_organize",
    }


@pytest.mark.asyncio
async def test_tool_descriptions_tell_the_model_to_ask_before_applying() -> None:
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}

    assert "moves NOTHING" in tools["propose_organize"].description
    assert "explicitly confirmed" in tools["apply_organize"].description


@pytest.mark.asyncio
async def test_list_and_find_return_json(
    runtime: server.Runtime, home: Path, touch: Callable[..., Path]
) -> None:
    touch(home / "Documentos" / "informe.pdf")

    listing = json.loads(await server.list_dir("~/Documentos"))
    found = json.loads(await server.find_files("informe"))

    assert listing["ok"] and listing["entries"][0]["name"] == "informe.pdf"
    assert found["ok"] and found["results"][0]["path"] == "~/Documentos/informe.pdf"


@pytest.mark.asyncio
async def test_policy_denials_come_back_as_ok_false_not_as_exceptions(
    runtime: server.Runtime,
) -> None:
    for call in (
        server.list_dir("/etc"),
        server.list_dir("~/.ssh"),
        server.propose_organize("~"),
        server.open_app("borrar todo"),
        server.apply_organize("../../etc/passwd"),
    ):
        payload = json.loads(await call)
        assert payload["ok"] is False and payload["error"]


@pytest.mark.asyncio
async def test_organize_flow_through_the_tools(
    runtime: server.Runtime, downloads: Path, touch: Callable[..., Path]
) -> None:
    touch(downloads / "a.pdf", "A")

    plan = json.loads(await server.propose_organize("~/Descargas"))
    assert (downloads / "a.pdf").exists()  # proposing moved nothing

    applied = json.loads(await server.apply_organize(plan["plan_id"]))
    assert applied["moved"] == 1 and (downloads / "PDF" / "a.pdf").exists()

    undone = json.loads(await server.undo_organize())
    assert undone["restored"] == 1 and (downloads / "a.pdf").exists()


def test_main_exits_with_a_readable_message_on_an_invalid_config(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken() -> None:
        raise ConfigError("pc-control.json no es válido: paths.allowed_roots")

    monkeypatch.setattr(server, "get_runtime", broken)

    with pytest.raises(SystemExit) as exc_info:
        server.main()

    assert exc_info.value.code == 2
    assert "pc-control.json no es válido" in capsys.readouterr().err


def test_runtime_is_built_from_the_json_and_falls_back_when_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, home: Path
) -> None:
    from mcp_pc_control.config import Settings

    settings = Settings(
        _env_file=None,
        pc_control_config=tmp_path / "no-existe.json",
        pc_staging_dir=tmp_path / "s",
        pc_history_dir=tmp_path / "h",
        pc_home=home,
    )
    monkeypatch.setattr(server, "get_settings", lambda: settings)
    monkeypatch.setattr(server, "_runtime", None)

    runtime = server.get_runtime()

    assert runtime.apps == {} and runtime.policy.organize_roots == []
    assert isinstance(runtime.policy, PathPolicy)
    assert PathsPolicy().allowed_roots == ["~"]
