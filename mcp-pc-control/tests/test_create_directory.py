from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

import mcp_pc_control.server as server
from mcp_pc_control.config import AppSpec, SystemPolicy, TargetsPolicy
from mcp_pc_control.errors import PlanError, PolicyError
from mcp_pc_control.fileops import FileActions
from mcp_pc_control.organize import Organizer
from mcp_pc_control.policy import PathPolicy


def test_create_nested_directory_and_idempotency(policy: PathPolicy, tmp_path: Path, home: Path) -> None:
    files = FileActions(policy, tmp_path / "history", tmp_path / "trash")

    first = files.create_directory("~/Documentos/VitaOS/Nueva/Subcarpeta")
    assert first["created"] is True
    assert (home / "Documentos" / "VitaOS" / "Nueva" / "Subcarpeta").is_dir()

    second = files.create_directory("~/Documentos/VitaOS/Nueva/Subcarpeta")
    assert second["created"] is False
    assert second["created_dirs"] == []


def test_create_directory_rejects_existing_file_and_blocked_paths(
    policy: PathPolicy, tmp_path: Path, home: Path, touch: Callable[..., Path]
) -> None:
    files = FileActions(policy, tmp_path / "history", tmp_path / "trash")
    touch(home / "Documentos" / "nota.txt")

    with pytest.raises(PlanError):
        files.create_directory("~/Documentos/nota.txt")

    with pytest.raises(PolicyError):
        files.create_directory("~/.ssh/carpeta_prohibida")

    with pytest.raises(PolicyError):
        files.create_directory("/tmp/fuera_de_write_roots")


@pytest.mark.asyncio
async def test_create_directory_mcp_tool(
    monkeypatch: pytest.MonkeyPatch, policy: PathPolicy, tmp_path: Path, home: Path
) -> None:
    rt = server.Runtime(
        policy=policy,
        organizer=Organizer(policy, tmp_path / "staging", tmp_path / "history"),
        files=FileActions(policy, tmp_path / "history", tmp_path / "trash"),
        apps={"obsidian": AppSpec(command=["obsidian"])},
        targets=TargetsPolicy(),
        system=SystemPolicy(),
    )
    monkeypatch.setattr(server, "_runtime", rt)

    raw = await server.create_directory("~/Documentos/VitaOS/CarpetaVoz")
    payload = json.loads(raw)
    assert payload["path"] == "~/Documentos/VitaOS/CarpetaVoz"
    assert payload["created"] is True
    assert (home / "Documentos" / "VitaOS" / "CarpetaVoz").is_dir()
