import json
from collections.abc import Callable
from pathlib import Path

import pytest

import mcp_pc_control.server as server
from mcp_pc_control.academic import AcademicOrganizer
from mcp_pc_control.config import AppSpec, ConfigError, Settings, SystemPolicy, TargetsPolicy
from mcp_pc_control.fileops import FileActions
from mcp_pc_control.organize import Organizer
from mcp_pc_control.policy import PathPolicy

ALL_TOOLS = {
    "open_target",
    "media_control",
    "system_control",
    "window_control",
    "list_dir",
    "read_text_file",
    "find_files",
    "create_directory",
    "move_file",
    "trash_file",
    "undo_file_action",
    "propose_organize",
    "apply_organize",
    "discard_organize",
    "undo_organize",
    "propose_academic_migration",
    "update_academic_migration",
    "apply_academic_migration",
    "discard_academic_migration",
    "undo_academic_migration",
}
# These change or remove things: Troko holds them until the user confirms.
DESTRUCTIVE_TOOLS = {
    "move_file",
    "trash_file",
    "undo_file_action",
    "apply_organize",
    "undo_organize",
    "apply_academic_migration",
    "undo_academic_migration",
}


@pytest.fixture()
def runtime(
    monkeypatch: pytest.MonkeyPatch, policy: PathPolicy, tmp_path: Path, downloads: Path
) -> server.Runtime:
    rt = server.Runtime(
        policy=policy,
        organizer=Organizer(policy, tmp_path / "staging", tmp_path / "history"),
        academic=AcademicOrganizer(policy, tmp_path / "staging", tmp_path / "history"),
        files=FileActions(policy, tmp_path / "history", tmp_path / "trash"),
        apps={"obsidian": AppSpec(command=["obsidian"])},
        targets=TargetsPolicy(),
        system=SystemPolicy(),
    )
    monkeypatch.setattr(server, "_runtime", rt)
    return rt


@pytest.mark.asyncio
async def test_all_tools_are_registered() -> None:
    assert {tool.name for tool in await server.mcp.list_tools()} == ALL_TOOLS


@pytest.mark.asyncio
async def test_exactly_the_tools_that_change_things_are_marked_destructive() -> None:
    marked = {
        tool.name
        for tool in await server.mcp.list_tools()
        if tool.annotations is not None and tool.annotations.destructive_hint
    }

    assert marked == DESTRUCTIVE_TOOLS


@pytest.mark.asyncio
async def test_descriptions_guide_the_model_through_the_confirmation_flow() -> None:
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}

    assert "moves NOTHING" in tools["propose_organize"].description
    assert "right away" in tools["propose_organize"].description
    for name in ("move_file", "trash_file"):
        assert "confirmation" in tools[name].description
    assert "never deletes permanently" in tools["trash_file"].description.lower()


@pytest.mark.asyncio
async def test_list_and_find_return_json(
    runtime: server.Runtime, home: Path, touch: Callable[..., Path]
) -> None:
    touch(home / "Documentos" / "informe.pdf")
    touch(home / "Documentos" / "nota.md", "# Hola\nContenido")

    listing = json.loads(await server.list_dir("~/Documentos"))
    tree = json.loads(await server.list_dir("~", depth=2))
    found = json.loads(await server.find_files("informe"))
    read = json.loads(await server.read_text_file("~/Documentos/nota.md"))

    assert listing["ok"] and listing["entries"][0]["name"] == "informe.pdf"
    assert tree["ok"] and any(e.get("relative_path") == "Documentos/nota.md" for e in tree["entries"])
    assert found["ok"] and found["results"][0]["path"] == "~/Documentos/informe.pdf"
    assert read["ok"] and read["content"] == "# Hola\nContenido"


@pytest.mark.asyncio
async def test_policy_denials_come_back_as_ok_false_not_as_exceptions(
    runtime: server.Runtime, home: Path
) -> None:
    for call in (
        server.list_dir("/etc"),
        server.list_dir("~/.ssh"),
        server.propose_organize("~"),
        server.open_target("ssh://servidor"),
        server.apply_organize("../../etc/passwd"),
        server.trash_file("~"),
        server.move_file("~/nada", "~/algo"),
        server.undo_file_action("../x"),
        server.media_control("rm -rf /"),
        server.system_control("reboot"),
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


@pytest.mark.asyncio
async def test_move_trash_and_undo_flow_through_the_tools(
    runtime: server.Runtime, home: Path, tmp_path: Path, touch: Callable[..., Path]
) -> None:
    touch(home / "Descargas" / "factura.pdf", "F")
    touch(home / "viejo.txt", "V")

    moved = json.loads(await server.move_file("~/Descargas/factura.pdf", "~/Documentos/Facturas/"))
    assert moved["ok"] and (home / "Documentos/Facturas/factura.pdf").read_text() == "F"

    trashed = json.loads(await server.trash_file("~/viejo.txt"))
    assert trashed["ok"] and (tmp_path / "trash/files/viejo.txt").exists()

    assert json.loads(await server.undo_file_action())["kind"] == "trash"
    assert (home / "viejo.txt").read_text() == "V"
    assert json.loads(await server.undo_file_action())["kind"] == "move"
    assert (home / "Descargas/factura.pdf").read_text() == "F"


@pytest.mark.asyncio
async def test_open_media_and_system_are_wired_to_their_modules(
    runtime: server.Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, object] = {}

    def fake_open(target: str, **kwargs: object) -> dict:
        seen["open"] = (target, kwargs["apps"], kwargs["targets"], kwargs["confirmed"])
        return {"ok": True, "status": "opened"}

    monkeypatch.setattr(server, "domain_open_target", fake_open)
    monkeypatch.setattr(
        server, "domain_media_control", lambda action, player: {"ok": True, "media": (action, player)}
    )
    monkeypatch.setattr(
        server,
        "domain_system_control",
        lambda action, value, policy: {"ok": True, "system": (action, value, policy.max_volume_percent)},
    )

    assert json.loads(await server.open_target("spotify", True))["status"] == "opened"
    assert seen["open"] == ("spotify", runtime.apps, runtime.targets, True)
    assert json.loads(await server.media_control("next", "spotify"))["media"] == ["next", "spotify"]
    assert json.loads(await server.system_control("volume_set", 30))["system"] == ["volume_set", 30, 100]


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


def test_runtime_falls_back_to_the_safe_policy_when_the_file_is_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, home: Path
) -> None:
    settings = Settings(
        _env_file=None,
        pc_control_config=tmp_path / "no-existe.json",
        pc_staging_dir=tmp_path / "s",
        pc_history_dir=tmp_path / "h",
        pc_trash_dir=tmp_path / "t",
        pc_home=home,
    )
    monkeypatch.setattr(server, "get_settings", lambda: settings)
    monkeypatch.setattr(server, "_runtime", None)

    rt = server.get_runtime()

    assert rt.apps == {} and rt.policy.organize_roots == [] and rt.policy.write_roots == []
    assert rt.targets.uri_schemes == [] and rt.targets.desktop_apps is False


def test_runtime_reads_the_shipped_json_and_the_default_trash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, home: Path
) -> None:
    settings = Settings(
        _env_file=None,
        pc_staging_dir=tmp_path / "s",
        pc_history_dir=tmp_path / "h",
        pc_home=home,
    )
    monkeypatch.setattr(server, "get_settings", lambda: settings)
    monkeypatch.setattr(server, "_runtime", None)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)

    rt = server.get_runtime()

    assert rt.policy.write_roots == [home / "Descargas", home / "Documentos"]
    assert rt.policy.organize_roots == [home / "Descargas", home / "Documentos"]
    assert rt.files.trash_dir == home / ".local/share/Trash"
    assert rt.targets.desktop_apps is True
