from collections.abc import Callable
from pathlib import Path

import pytest

from mcp_pc_control.errors import PlanError, PolicyError
from mcp_pc_control.files import find_files, list_dir, read_text_file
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


class TestListDirTree:
    def test_depth_two_includes_nested_relative_paths_and_skips_hidden(
        self, policy: PathPolicy, home: Path, touch: Callable[..., Path]
    ) -> None:
        touch(home / "VitaOS" / "00 System" / "Architecture.md", "# Arch")
        touch(home / "VitaOS" / ".obsidian" / "app.json", "{}")
        touch(home / "VitaOS" / "Home.md", "# Home")

        tree = list_dir(policy, "~/VitaOS", depth=2)
        rels = [e["relative_path"] for e in tree["entries"]]
        assert "00 System" in rels
        assert "00 System/Architecture.md" in rels
        assert "Home.md" in rels
        assert all(".obsidian" not in r for r in rels)


class TestReadTextFile:
    def test_reads_markdown_file_within_allowed_roots(
        self, policy: PathPolicy, home: Path, touch: Callable[..., Path]
    ) -> None:
        touch(home / "VitaOS" / "00 System" / "Architecture.md", "# Architecture\nReglas de VitaOS")

        res = read_text_file(policy, "~/VitaOS/00 System/Architecture.md")
        assert res["ok"] is True
        assert res["path"] == "~/VitaOS/00 System/Architecture.md"
        assert "Reglas de VitaOS" in res["content"]
        assert res["truncated"] is False
        assert res["next_offset"] is None

    def test_truncates_and_paginates_with_offset(
        self, policy: PathPolicy, home: Path, touch: Callable[..., Path]
    ) -> None:
        touch(home / "largo.md", "A" * 300 + "B" * 100)

        p1 = read_text_file(policy, "~/largo.md", max_chars=250, offset=0)
        assert p1["truncated"] is True
        assert p1["returned_chars"] == 250
        assert p1["next_offset"] == 250

        p2 = read_text_file(policy, "~/largo.md", max_chars=250, offset=250)
        assert p2["truncated"] is False
        assert p2["content"] == ("A" * 50 + "B" * 100)
        assert p2["next_offset"] is None

    def test_blocks_sensitive_files_binaries_and_symlinks(
        self, make_policy: Callable[..., PathPolicy], home: Path, touch: Callable[..., Path], tmp_path: Path
    ) -> None:
        policy = make_policy(blocked=["**/.env", "**/.obsidian"])
        touch(home / ".ssh" / "id_rsa", "SECRET")
        touch(home / "proj" / ".env", "KEY=123")
        touch(home / "doc.pdf", "%PDF-1.4")
        (home / "raw.txt").write_bytes(b"\x00\x01\x02binary")
        (tmp_path / "out.txt").write_text("outside")
        (home / "link.txt").symlink_to(tmp_path / "out.txt")

        with pytest.raises(PolicyError):
            read_text_file(policy, "~/.ssh/id_rsa")
        with pytest.raises(PolicyError):
            read_text_file(policy, "~/proj/.env")
        with pytest.raises(PlanError, match="binario"):
            read_text_file(policy, "~/doc.pdf")
        with pytest.raises(PlanError, match="binarios"):
            read_text_file(policy, "~/raw.txt")
        with pytest.raises(PlanError, match="enlace simbólico"):
            read_text_file(policy, "~/link.txt")
