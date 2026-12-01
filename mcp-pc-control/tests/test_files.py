from collections.abc import Callable
from pathlib import Path

import pytest

from mcp_pc_control.errors import PlanError, PolicyError
from mcp_pc_control.files import find_files, list_dir
from mcp_pc_control.policy import PathPolicy


class TestListDir:
    def test_lists_folders_first_then_files_without_hidden_ones(
        self, policy: PathPolicy, home: Path, touch: Callable[..., Path]
    ) -> None:
        touch(home / "zeta.txt")
        touch(home / "Alfa.txt", "hola")
        (home / "Proyectos").mkdir()
        (home / ".oculto").mkdir()

        result = list_dir(policy, "~")

        assert [(e["name"], e["kind"]) for e in result["entries"]] == [
            ("Proyectos", "folder"),
            ("Alfa.txt", "file"),
            ("zeta.txt", "file"),
        ]
        assert result["entries"][1]["size_bytes"] == 4
        assert result["path"] == "~" and result["truncated"] is False

    def test_hides_protected_entries(
        self, make_policy: Callable[..., PathPolicy], home: Path, touch: Callable[..., Path]
    ) -> None:
        policy = make_policy(blocked=["~/privado"])
        (home / "privado").mkdir()
        (home / "publico").mkdir()

        assert [e["name"] for e in list_dir(policy, "~")["entries"]] == ["publico"]

    def test_truncates_long_listings(self, policy: PathPolicy, home: Path) -> None:
        for i in range(5):
            (home / f"d{i}").mkdir()

        result = list_dir(policy, "~", limit=3)

        assert result["count"] == 5 and len(result["entries"]) == 3 and result["truncated"]

    def test_errors(self, policy: PathPolicy, home: Path) -> None:
        (home / "a.txt").write_text("x")
        with pytest.raises(PlanError):
            list_dir(policy, "~/no-existe")
        with pytest.raises(PlanError):
            list_dir(policy, "~/a.txt")
        with pytest.raises(PolicyError):
            list_dir(policy, "/etc")
        with pytest.raises(PolicyError):
            list_dir(policy, "~/.ssh")


class TestFindFiles:
    def test_matches_all_words_ignoring_case_and_accents(
        self, policy: PathPolicy, home: Path, touch: Callable[..., Path]
    ) -> None:
        touch(home / "Documentos" / "Informe Final Año.pdf")
        touch(home / "Documentos" / "informe parcial.pdf")
        touch(home / "notas.txt")

        found = find_files(policy, "INFORME final ano")

        assert [r["name"] for r in found["results"]] == ["Informe Final Año.pdf"]
        assert found["results"][0]["path"] == "~/Documentos/Informe Final Año.pdf"
        assert found["truncated"] is False

    def test_finds_folders_too(self, policy: PathPolicy, home: Path) -> None:
        (home / "Proyectos" / "troko").mkdir(parents=True)

        assert [(r["name"], r["kind"]) for r in find_files(policy, "troko")["results"]] == [
            ("troko", "folder")
        ]

    def test_never_looks_into_hidden_or_protected_folders(
        self, make_policy: Callable[..., PathPolicy], home: Path, touch: Callable[..., Path]
    ) -> None:
        policy = make_policy(blocked=["~/privado"])
        touch(home / ".cache" / "clave.txt")
        touch(home / "privado" / "clave.txt")
        touch(home / ".ssh" / "clave.txt")
        touch(home / "Proyectos" / "app" / ".git" / "clave.txt")
        touch(home / "Proyectos" / "app" / "clave.txt")

        found = find_files(policy, "clave")

        assert [r["path"] for r in found["results"]] == ["~/Proyectos/app/clave.txt"]

    def test_skips_symlinks(self, policy: PathPolicy, home: Path, tmp_path: Path) -> None:
        (tmp_path / "fuera.txt").write_text("x")
        (home / "fuera.txt").symlink_to(tmp_path / "fuera.txt")

        assert find_files(policy, "fuera")["results"] == []

    def test_respects_max_results(self, policy: PathPolicy, home: Path) -> None:
        for i in range(5):
            (home / f"foto{i}.png").write_text("x")

        found = find_files(policy, "foto", max_results=2)

        assert found["count"] == 2 and found["truncated"] is True
        assert found["stopped_because"] == "max_results"

    def test_stops_when_the_time_budget_runs_out(self, policy: PathPolicy, home: Path) -> None:
        for i in range(3):
            (home / f"d{i}").mkdir()
        ticks = iter(range(100))

        found = find_files(policy, "nada", clock=lambda: float(next(ticks)), seconds=0.5)

        assert found["truncated"] is True and found["stopped_because"] == "timeout"

    def test_depth_limit(self, policy: PathPolicy, home: Path, touch: Callable[..., Path]) -> None:
        touch(home / "a" / "b" / "c" / "profundo.txt")

        assert find_files(policy, "profundo", max_depth=2)["results"] == []
        assert len(find_files(policy, "profundo", max_depth=3)["results"]) == 1

    def test_errors(self, policy: PathPolicy, home: Path) -> None:
        with pytest.raises(PlanError):
            find_files(policy, "   ")
        with pytest.raises(PolicyError):
            find_files(policy, "x", "/etc")
        with pytest.raises(PlanError):
            find_files(policy, "x", "~/no-existe")
