import json
import os
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from mcp_pc_control.errors import PlanError, PolicyError
from mcp_pc_control.organize import MAX_MOVES, Organizer, category_for
from mcp_pc_control.policy import PathPolicy

Touch = Callable[..., Path]


def _plan_file(organizer: Organizer, plan_id: str) -> Path:
    return organizer.staging_dir / f"{plan_id}.json"


def _tree(folder: Path) -> list[str]:
    return sorted(str(p.relative_to(folder)) for p in folder.rglob("*"))


class TestCategories:
    @pytest.mark.parametrize(
        ("name", "category"),
        [
            ("foto.JPG", "Imágenes"),
            ("tesis.pdf", "PDF"),
            ("notas.md", "Documentos"),
            ("datos.csv", "Hojas de cálculo"),
            ("clase.pptx", "Presentaciones"),
            ("cancion.mp3", "Audio"),
            ("peli.mkv", "Video"),
            ("backup.tar.gz", "Comprimidos"),
            ("script.py", "Código"),
            ("Fedora.iso", "Instaladores"),
            ("raro.xyz", "Otros"),
            ("sin_extension", "Otros"),
        ],
    )
    def test_category_for(self, name: str, category: str) -> None:
        assert category_for(name) == category


class TestPropose:
    def test_builds_a_plan_without_touching_the_disk(
        self, organizer: Organizer, downloads: Path, touch: Touch
    ) -> None:
        touch(downloads / "a.pdf")
        touch(downloads / "b.pdf")
        touch(downloads / "foto.png")
        before = _tree(downloads)

        result = organizer.propose("~/Descargas")

        assert _tree(downloads) == before  # NOTHING moved, no folders created
        assert result["total_moves"] == 3
        assert result["per_folder"] == {"PDF": 2, "Imágenes": 1}
        assert result["folder"] == "~/Descargas"
        assert "NADA se ha movido" in result["note"]
        plan = json.loads(_plan_file(organizer, result["plan_id"]).read_text())
        assert {Path(m["dst"]).parent.name for m in plan["moves"]} == {"PDF", "Imágenes"}

    def test_skips_what_must_not_be_moved(
        self, organizer: Organizer, downloads: Path, touch: Touch, tmp_path: Path
    ) -> None:
        touch(downloads / "bueno.pdf")
        touch(downloads / ".oculto.pdf")
        touch(downloads / "a medias.pdf.part")
        touch(downloads / "recien.pdf", age=1)  # may still be downloading
        (downloads / "carpeta").mkdir()
        (tmp_path / "real.pdf").write_text("x")
        (downloads / "enlace.pdf").symlink_to(tmp_path / "real.pdf")

        result = organizer.propose("~/Descargas")

        assert result["total_moves"] == 1
        assert result["skipped"] == {
            "ocultos": 1,
            "descargas incompletas": 1,
            "recientes (menos de 1 minuto)": 1,
            "carpetas": 1,
            "enlaces simbólicos": 1,
        }

    def test_name_clashes_get_a_suffix_instead_of_overwriting(
        self, organizer: Organizer, downloads: Path, touch: Touch
    ) -> None:
        touch(downloads / "PDF" / "a.pdf", "ya estaba")
        touch(downloads / "a.pdf", "nuevo")

        result = organizer.propose("~/Descargas")

        plan = json.loads(_plan_file(organizer, result["plan_id"]).read_text())
        assert [Path(m["dst"]).name for m in plan["moves"]] == ["a (1).pdf"]

    def test_group_by_date_uses_the_modification_month(
        self, organizer: Organizer, downloads: Path, touch: Touch
    ) -> None:
        touch(downloads / "a.txt", age=time.time() - time.mktime((2025, 3, 15, 12, 0, 0, 0, 0, -1)))

        result = organizer.propose("~/Descargas", by="date")

        assert result["per_folder"] == {"2025-03": 1}

    def test_a_file_named_like_a_category_folder_is_not_clobbered(
        self, organizer: Organizer, downloads: Path, touch: Touch
    ) -> None:
        touch(downloads / "PDF")  # a FILE called PDF
        touch(downloads / "a.pdf")

        result = organizer.propose("~/Descargas")

        # a.pdf is skipped (its folder name is taken by a file); the file "PDF" itself
        # is a normal candidate and goes to "Otros".
        assert result["skipped"] == {"choca con algo llamado 'PDF'": 1}
        assert result["per_folder"] == {"Otros": 1}
        plan = json.loads(_plan_file(organizer, result["plan_id"]).read_text())
        assert [Path(m["src"]).name for m in plan["moves"]] == ["PDF"]

    def test_empty_folder_gives_no_plan(self, organizer: Organizer, downloads: Path) -> None:
        result = organizer.propose("~/Descargas")

        assert result["plan_id"] is None and result["total_moves"] == 0
        assert not organizer.staging_dir.exists()

    def test_caps_the_size_of_a_plan(
        self, organizer: Organizer, downloads: Path, touch: Touch
    ) -> None:
        for i in range(MAX_MOVES + 3):
            touch(downloads / f"f{i:04}.txt")

        result = organizer.propose("~/Descargas")

        assert result["total_moves"] == MAX_MOVES and result["truncated"] is True

    def test_only_organize_roots_are_allowed(
        self, organizer: Organizer, home: Path, downloads: Path
    ) -> None:
        (home / "Proyectos").mkdir()

        with pytest.raises(PolicyError):
            organizer.propose("~/Proyectos")
        with pytest.raises(PolicyError):
            organizer.propose("~")
        with pytest.raises(PlanError):
            organizer.propose("~/Descargas", by="tamaño")

    def test_nothing_to_organize_with_the_safe_default_policy(
        self, make_policy: Callable[..., PathPolicy], tmp_path: Path, downloads: Path
    ) -> None:
        empty = Organizer(make_policy(organize=[]), tmp_path / "s", tmp_path / "h")

        with pytest.raises(PolicyError, match="organize_roots"):
            empty.propose("~/Descargas")

    def test_blocked_folders_cannot_be_organized(
        self, make_policy: Callable[..., PathPolicy], tmp_path: Path, home: Path
    ) -> None:
        (home / ".ssh").mkdir()
        organizer = Organizer(make_policy(organize=["~"]), tmp_path / "s", tmp_path / "h")

        with pytest.raises(PolicyError, match="bloqueada"):
            organizer.propose("~/.ssh")

    def test_refuses_blind_extension_organize_on_obsidian_or_vitaos_vaults(
        self, make_policy: Callable[..., PathPolicy], tmp_path: Path, home: Path, touch: Touch
    ) -> None:
        vault = home / "Documentos" / "VitaOS"
        (vault / ".obsidian").mkdir(parents=True)
        (vault / "00 System").mkdir()
        (vault / "05 References").mkdir()
        touch(vault / "E.T.pdf", "pdf")
        organizer = Organizer(make_policy(organize=["~"]), tmp_path / "s", tmp_path / "h")

        with pytest.raises(PlanError, match="move_file"):
            organizer.propose("~/Documentos/VitaOS")

    def test_refuses_blind_extension_organize_on_numbered_vitaos_structure(
        self, make_policy: Callable[..., PathPolicy], tmp_path: Path, home: Path, touch: Touch
    ) -> None:
        vault = home / "Documentos" / "MiVault"
        (vault / "00 System").mkdir(parents=True)
        (vault / "01 Inbox").mkdir()
        (vault / "05 References").mkdir()
        touch(vault / "E.T.pdf", "pdf")
        organizer = Organizer(make_policy(organize=["~"]), tmp_path / "s", tmp_path / "h")

        with pytest.raises(PlanError, match="move_file"):
            organizer.propose("~/Documentos/MiVault")


class TestApply:
    def _propose(self, organizer: Organizer, downloads: Path, touch: Touch) -> str:
        touch(downloads / "a.pdf", "contenido a")
        touch(downloads / "foto.png", "contenido foto")
        return organizer.propose("~/Descargas")["plan_id"]

    def test_moves_the_files_and_keeps_their_content(
        self, organizer: Organizer, downloads: Path, touch: Touch
    ) -> None:
        plan_id = self._propose(organizer, downloads, touch)

        result = organizer.apply(plan_id)

        assert result["moved"] == 2 and result["skipped"] == [] and result["can_undo"]
        assert _tree(downloads) == ["Imágenes", "Imágenes/foto.png", "PDF", "PDF/a.pdf"]
        assert (downloads / "PDF" / "a.pdf").read_text() == "contenido a"
        assert not _plan_file(organizer, plan_id).exists()  # a plan is single-use
        history = json.loads((organizer.history_dir / f"{plan_id}.json").read_text())
        assert len(history["moves"]) == 2 and history["undone_at"] is None

    def test_a_plan_cannot_be_applied_twice(
        self, organizer: Organizer, downloads: Path, touch: Touch
    ) -> None:
        plan_id = self._propose(organizer, downloads, touch)
        organizer.apply(plan_id)

        with pytest.raises(PlanError, match="No existe ese plan"):
            organizer.apply(plan_id)

    def test_never_overwrites_a_file_that_appeared_after_the_proposal(
        self, organizer: Organizer, downloads: Path, touch: Touch
    ) -> None:
        plan_id = self._propose(organizer, downloads, touch)
        touch(downloads / "PDF" / "a.pdf", "otro archivo importante")  # shows up meanwhile

        organizer.apply(plan_id)

        assert (downloads / "PDF" / "a.pdf").read_text() == "otro archivo importante"
        assert (downloads / "PDF" / "a (1).pdf").read_text() == "contenido a"

    def test_a_file_that_vanished_is_skipped_not_fatal(
        self, organizer: Organizer, downloads: Path, touch: Touch
    ) -> None:
        plan_id = self._propose(organizer, downloads, touch)
        (downloads / "a.pdf").unlink()

        result = organizer.apply(plan_id)

        assert result["moved"] == 1
        assert result["skipped"] == [{"file": "a.pdf", "reason": "ya no está ahí"}]
        assert not (downloads / "PDF").exists()  # no empty leftover folder

    def test_nothing_moves_if_every_file_vanished(
        self, organizer: Organizer, downloads: Path, touch: Touch
    ) -> None:
        plan_id = self._propose(organizer, downloads, touch)
        (downloads / "a.pdf").unlink()
        (downloads / "foto.png").unlink()

        result = organizer.apply(plan_id)

        assert result["moved"] == 0 and result["can_undo"] is False
        assert not organizer.history_dir.exists()

    def test_expired_plans_are_refused_and_removed(
        self, policy: PathPolicy, tmp_path: Path, downloads: Path, touch: Touch
    ) -> None:
        clock = [time.time()]
        organizer = Organizer(policy, tmp_path / "s", tmp_path / "h", now=lambda: clock[0])
        plan_id = self._propose(organizer, downloads, touch)

        clock[0] += 25 * 3600
        with pytest.raises(PlanError, match="caducó"):
            organizer.apply(plan_id)

        assert not _plan_file(organizer, plan_id).exists()
        assert (downloads / "a.pdf").exists()

    @pytest.mark.parametrize("bad_id", ["../../etc/passwd", "x", "20260101-000000-zzzzzz"])
    def test_plan_ids_cannot_point_outside_the_staging_folder(
        self, organizer: Organizer, bad_id: str
    ) -> None:
        for call in (organizer.apply, organizer.discard, organizer.undo):
            with pytest.raises(PlanError, match="no válido"):
                call(bad_id)

    def test_an_empty_id_is_refused_for_apply_and_discard(self, organizer: Organizer) -> None:
        for call in (organizer.apply, organizer.discard):
            with pytest.raises(PlanError, match="no válido"):
                call("")

    def test_undo_treats_an_empty_id_as_the_latest_plan(self, organizer: Organizer) -> None:
        """Models often send "" for an optional argument."""
        with pytest.raises(PlanError, match="No hay ningún plan aplicado"):
            organizer.undo("")

    @pytest.mark.parametrize(
        "tamper",
        [
            lambda plan, home, d: plan["moves"][0].update(dst=str(d / ".." / "fuera.pdf")),
            lambda plan, home, d: plan["moves"][0].update(dst=str(d / "PDF" / ".." / ".." / "x")),
            lambda plan, home, d: plan["moves"][0].update(src=str(home / "otra" / "a.pdf")),
            lambda plan, home, d: plan["moves"][0].update(src=str(d / "sub" / "a.pdf")),
            lambda plan, home, d: plan["moves"][0].update(dst=str(d / ".oculto" / "a.pdf")),
            lambda plan, home, d: plan.update(root=str(home)),
            lambda plan, home, d: plan["moves"].append({"src": "x"}),
            lambda plan, home, d: plan.pop("moves"),
        ],
    )
    def test_a_tampered_plan_is_rejected_before_anything_moves(
        self, organizer: Organizer, downloads: Path, home: Path, touch: Touch, tamper: Callable
    ) -> None:
        plan_id = self._propose(organizer, downloads, touch)
        path = _plan_file(organizer, plan_id)
        plan = json.loads(path.read_text())
        tamper(plan, home, downloads)
        path.write_text(json.dumps(plan))
        before = _tree(downloads)

        with pytest.raises((PlanError, PolicyError)):
            organizer.apply(plan_id)

        assert _tree(downloads) == before and not (home / "fuera.pdf").exists()

    def test_a_corrupt_plan_file_is_reported(
        self, organizer: Organizer, downloads: Path, touch: Touch
    ) -> None:
        plan_id = self._propose(organizer, downloads, touch)
        _plan_file(organizer, plan_id).write_text("{ roto")

        with pytest.raises(PlanError, match="dañado"):
            organizer.apply(plan_id)

    def test_a_category_folder_replaced_by_a_symlink_is_not_followed(
        self, organizer: Organizer, downloads: Path, touch: Touch, tmp_path: Path
    ) -> None:
        plan_id = self._propose(organizer, downloads, touch)
        elsewhere = tmp_path / "otro-disco"
        elsewhere.mkdir()
        (downloads / "PDF").symlink_to(elsewhere)

        result = organizer.apply(plan_id)

        assert list(elsewhere.iterdir()) == []  # nothing leaked through the link
        assert result["moved"] == 1  # only the image
        assert (downloads / "a.pdf").exists()


class TestDiscard:
    def test_discard_removes_the_plan_and_moves_nothing(
        self, organizer: Organizer, downloads: Path, touch: Touch
    ) -> None:
        touch(downloads / "a.pdf")
        plan_id = organizer.propose("~/Descargas")["plan_id"]

        assert organizer.discard(plan_id)["discarded"] is True

        assert not _plan_file(organizer, plan_id).exists()
        assert _tree(downloads) == ["a.pdf"]
        with pytest.raises(PlanError):
            organizer.discard(plan_id)
        with pytest.raises(PlanError):
            organizer.apply(plan_id)


class TestUndo:
    def _applied(self, organizer: Organizer, downloads: Path, touch: Touch) -> str:
        touch(downloads / "a.pdf", "A")
        touch(downloads / "foto.png", "F")
        plan_id = organizer.propose("~/Descargas")["plan_id"]
        organizer.apply(plan_id)
        return plan_id

    def test_puts_every_file_back_and_removes_the_folders_it_created(
        self, organizer: Organizer, downloads: Path, touch: Touch
    ) -> None:
        plan_id = self._applied(organizer, downloads, touch)

        result = organizer.undo(plan_id)

        assert result["restored"] == 2 and result["skipped"] == []
        assert _tree(downloads) == ["a.pdf", "foto.png"]
        assert (downloads / "a.pdf").read_text() == "A"

    def test_without_an_id_it_undoes_the_most_recent_plan(
        self, policy: PathPolicy, tmp_path: Path, downloads: Path, touch: Touch
    ) -> None:
        clock = [time.time()]
        organizer = Organizer(policy, tmp_path / "s", tmp_path / "h", now=lambda: clock[0])
        first = self._applied(organizer, downloads, touch)
        clock[0] += 120
        touch(downloads / "b.pdf", "B")
        second = organizer.propose("~/Descargas")["plan_id"]
        organizer.apply(second)

        assert organizer.undo()["plan_id"] == second
        assert (downloads / "b.pdf").exists() and (downloads / "PDF" / "a.pdf").exists()
        assert organizer.undo()["plan_id"] == first  # the next-latest, since 2nd is undone

    def test_cannot_undo_twice_or_with_nothing_applied(
        self, organizer: Organizer, downloads: Path, touch: Touch
    ) -> None:
        with pytest.raises(PlanError, match="No hay ningún plan aplicado"):
            organizer.undo()
        plan_id = self._applied(organizer, downloads, touch)
        organizer.undo(plan_id)

        with pytest.raises(PlanError, match="ya se deshizo"):
            organizer.undo(plan_id)
        with pytest.raises(PlanError, match="No hay ningún plan aplicado"):
            organizer.undo()

    def test_unknown_history_id(self, organizer: Organizer) -> None:
        with pytest.raises(PlanError, match="No hay historial"):
            organizer.undo("20260101-000000-abcdef")

    def test_never_overwrites_a_file_that_took_the_original_name(
        self, organizer: Organizer, downloads: Path, touch: Touch
    ) -> None:
        plan_id = self._applied(organizer, downloads, touch)
        touch(downloads / "a.pdf", "otro")  # something new now has the original name

        result = organizer.undo(plan_id)

        assert (downloads / "a.pdf").read_text() == "otro"
        assert (downloads / "PDF" / "a.pdf").read_text() == "A"  # stays safe in its folder
        assert result["restored"] == 1
        reason = "ya hay un archivo con ese nombre"
        assert result["skipped"] == [{"file": "a.pdf", "reason": reason}]

    def test_a_file_the_user_already_moved_away_is_skipped(
        self, organizer: Organizer, downloads: Path, touch: Touch
    ) -> None:
        plan_id = self._applied(organizer, downloads, touch)
        (downloads / "PDF" / "a.pdf").unlink()

        result = organizer.undo(plan_id)

        assert result["restored"] == 1
        assert result["skipped"][0]["reason"] == "ya no está en su nueva ubicación"

    def test_folders_that_still_have_files_are_kept(
        self, organizer: Organizer, downloads: Path, touch: Touch
    ) -> None:
        plan_id = self._applied(organizer, downloads, touch)
        touch(downloads / "PDF" / "mio.pdf")  # the user added something there meanwhile

        organizer.undo(plan_id)

        assert (downloads / "PDF" / "mio.pdf").exists()
        assert not (downloads / "Imágenes").exists()

    def test_a_tampered_history_is_rejected(
        self, organizer: Organizer, downloads: Path, home: Path, touch: Touch
    ) -> None:
        plan_id = self._applied(organizer, downloads, touch)
        path = organizer.history_dir / f"{plan_id}.json"
        history = json.loads(path.read_text())
        history["moves"][0]["src"] = str(home / "robado.pdf")  # would move a file out of the root
        path.write_text(json.dumps(history))

        with pytest.raises(PlanError):
            organizer.undo(plan_id)
        assert not (home / "robado.pdf").exists()


def test_organize_survives_a_second_round_after_new_downloads(
    organizer: Organizer, downloads: Path, touch: Touch
) -> None:
    touch(downloads / "a.pdf", "1")
    organizer.apply(organizer.propose("~/Descargas")["plan_id"])
    touch(downloads / "a.pdf", "2")  # same name downloaded again

    organizer.apply(organizer.propose("~/Descargas")["plan_id"])

    assert sorted(os.listdir(downloads / "PDF")) == ["a (1).pdf", "a.pdf"]
    assert (downloads / "PDF" / "a.pdf").read_text() == "1"
    assert (downloads / "PDF" / "a (1).pdf").read_text() == "2"
