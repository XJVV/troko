import errno
import json
import os
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from mcp_pc_control.errors import PlanError, PolicyError
from mcp_pc_control.fileops import FileActions, normalize_move_arguments
from mcp_pc_control.policy import PathPolicy

Touch = Callable[..., Path]


@pytest.fixture()
def actions(policy: PathPolicy, tmp_path: Path) -> FileActions:
    return FileActions(policy, tmp_path / "history", tmp_path / "trash")


def _tree(folder: Path) -> list[str]:
    return sorted(str(p.relative_to(folder)) for p in folder.rglob("*"))


class TestMove:
    def test_moves_a_file_into_an_existing_folder(
        self, actions: FileActions, home: Path, touch: Touch
    ) -> None:
        touch(home / "Descargas" / "tesis.pdf", "contenido")
        (home / "Documentos" / "Facturas").mkdir(parents=True)

        result = actions.move("~/Descargas/tesis.pdf", "~/Documentos/Facturas")

        assert result["moved"] == "~/Descargas/tesis.pdf → ~/Documentos/Facturas/tesis.pdf"
        assert (home / "Documentos/Facturas/tesis.pdf").read_text() == "contenido"
        assert not (home / "Descargas/tesis.pdf").exists()
        assert result["can_undo"] is True

    def test_renames_when_the_destination_is_a_new_path(
        self, actions: FileActions, home: Path, touch: Touch
    ) -> None:
        touch(home / "a.txt", "A")

        actions.move("~/a.txt", "~/b.txt")

        assert (home / "b.txt").read_text() == "A" and not (home / "a.txt").exists()

    def test_a_trailing_slash_means_into_this_folder_even_if_it_does_not_exist(
        self, actions: FileActions, home: Path, touch: Touch
    ) -> None:
        touch(home / "Descargas" / "factura.pdf", "F")

        result = actions.move("~/Descargas/factura.pdf", "~/Documentos/Facturas/")

        assert (home / "Documentos/Facturas/factura.pdf").read_text() == "F"
        assert result["moved"].endswith("~/Documentos/Facturas/factura.pdf")

    def test_an_extensionless_new_name_for_a_file_is_not_guessed(
        self, actions: FileActions, home: Path, touch: Touch
    ) -> None:
        touch(home / "factura.pdf", "F")

        with pytest.raises(PlanError, match="termina el destino en '/'"):
            actions.move("~/factura.pdf", "~/Documentos/Facturas")

        assert (home / "factura.pdf").exists() and not (home / "Documentos").exists()

    def test_renaming_with_an_extension_and_renaming_a_folder_still_work(
        self, actions: FileActions, home: Path, touch: Touch
    ) -> None:
        touch(home / "a.pdf", "A")
        touch(home / "Proyectos" / "app" / "x.py", "1")

        actions.move("~/a.pdf", "~/b.pdf")
        actions.move("~/Proyectos/app", "~/Proyectos/app-v2")  # folders have no extension

        assert (home / "b.pdf").read_text() == "A"
        assert (home / "Proyectos/app-v2/x.py").read_text() == "1"

    def test_creates_missing_folders_inside_the_write_roots(
        self, actions: FileActions, home: Path, touch: Touch
    ) -> None:
        touch(home / "a.txt")

        actions.move("~/a.txt", "~/Nuevo/Sub/a.txt")

        assert (home / "Nuevo/Sub/a.txt").exists()

    def test_moves_a_folder_with_everything_in_it(
        self, actions: FileActions, home: Path, touch: Touch
    ) -> None:
        touch(home / "Proyectos" / "app" / "src" / "main.py", "print(1)")

        actions.move("~/Proyectos/app", "~/Archivo/app")

        assert (home / "Archivo/app/src/main.py").read_text() == "print(1)"
        assert not (home / "Proyectos/app").exists()

    def test_never_overwrites(self, actions: FileActions, home: Path, touch: Touch) -> None:
        touch(home / "a.txt", "nuevo")
        touch(home / "Documentos" / "a.txt", "importante")

        with pytest.raises(PlanError, match="Ya existe"):
            actions.move("~/a.txt", "~/Documentos")

        assert (home / "Documentos/a.txt").read_text() == "importante"
        assert (home / "a.txt").read_text() == "nuevo"

    def test_a_failed_move_leaves_no_empty_folders_behind(
        self, actions: FileActions, home: Path, touch: Touch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        touch(home / "a.txt")
        monkeypatch.setattr(
            os, "link", lambda *a, **k: (_ for _ in ()).throw(OSError(errno.EXDEV, "cross-device"))
        )
        monkeypatch.setattr(
            os, "rename", lambda *a, **k: (_ for _ in ()).throw(OSError(errno.EXDEV, "cross-device"))
        )

        with pytest.raises(PlanError, match="entre discos"):
            actions.move("~/a.txt", "~/Nuevo/Sub/a.txt")

        assert (home / "a.txt").exists() and not (home / "Nuevo").exists()

    @pytest.mark.parametrize(
        ("src", "dst", "message"),
        [
            ("~/no-existe.txt", "~/x.txt", "No existe"),
            ("~/a.txt", "~/a.txt", "Ya está ahí"),
            ("~/a.txt", "~/.ssh/a.txt", "bloqueada"),
            ("~/.ssh/id_rsa", "~/x", "bloqueada"),
            ("~/a.txt", "/etc/a.txt", "fuera de las carpetas permitidas"),
        ],
    )
    def test_refusals(
        self, actions: FileActions, home: Path, touch: Touch, src: str, dst: str, message: str
    ) -> None:
        touch(home / "a.txt")
        touch(home / ".ssh" / "id_rsa", "SECRETO")

        with pytest.raises((PlanError, PolicyError), match=message):
            actions.move(src, dst)

        assert (home / ".ssh/id_rsa").read_text() == "SECRETO"

    def test_a_folder_cannot_go_inside_itself(self, actions: FileActions, home: Path) -> None:
        (home / "Proyectos" / "app").mkdir(parents=True)

        with pytest.raises(PlanError, match="dentro de sí misma"):
            actions.move("~/Proyectos/app", "~/Proyectos/app/sub")

    def test_symlinks_are_not_moved(
        self, actions: FileActions, home: Path, touch: Touch, tmp_path: Path
    ) -> None:
        (tmp_path / "real.txt").write_text("x")
        (home / "atajo").symlink_to(tmp_path / "real.txt")

        with pytest.raises(PlanError, match="enlace simbólico"):
            actions.move("~/atajo", "~/otro")

    def test_roots_and_first_level_folders_are_protected(
        self, actions: FileActions, home: Path, touch: Touch
    ) -> None:
        (home / "Documentos").mkdir()
        touch(home / "suelto.txt")

        for protected in ("~", "~/Documentos"):
            with pytest.raises(PolicyError, match="primer nivel"):
                actions.move(protected, "~/Otro")
        actions.move("~/suelto.txt", "~/Documentos/suelto.txt")  # a first-level file is fine

    def test_disabled_without_write_roots(
        self, make_policy: Callable[..., PathPolicy], tmp_path: Path, home: Path, touch: Touch
    ) -> None:
        touch(home / "a.txt")
        disabled = FileActions(make_policy(write=[]), tmp_path / "h", tmp_path / "t")

        with pytest.raises(PolicyError, match="write_roots"):
            disabled.move("~/a.txt", "~/b.txt")
        with pytest.raises(PolicyError, match="write_roots"):
            disabled.trash("~/a.txt")


class TestTrash:
    def test_sends_a_file_to_the_xdg_trash_in_the_standard_format(
        self, actions: FileActions, home: Path, tmp_path: Path, touch: Touch
    ) -> None:
        touch(home / "Documentos" / "Año 2026.txt", "datos")

        result = actions.trash("~/Documentos/Año 2026.txt")

        assert result["trashed"] == "~/Documentos/Año 2026.txt" and result["can_undo"]
        assert not (home / "Documentos/Año 2026.txt").exists()
        assert (tmp_path / "trash/files/Año 2026.txt").read_text() == "datos"
        info = (tmp_path / "trash/info/Año 2026.txt.trashinfo").read_text().splitlines()
        assert info[0] == "[Trash Info]"
        assert info[1] == f"Path={home}/Documentos/A%C3%B1o%202026.txt"
        assert info[2].startswith("DeletionDate=") and "T" in info[2]
        time.strptime(info[2].split("=", 1)[1], "%Y-%m-%dT%H:%M:%S")

    def test_name_clashes_in_the_trash_get_a_number(
        self, actions: FileActions, home: Path, tmp_path: Path, touch: Touch
    ) -> None:
        for content in ("uno", "dos", "tres"):
            touch(home / "a.txt", content)
            actions.trash("~/a.txt")

        files = tmp_path / "trash/files"
        assert sorted(p.name for p in files.iterdir()) == ["a.2.txt", "a.3.txt", "a.txt"]
        assert (files / "a.2.txt").read_text() == "dos"

    def test_folders_go_to_the_trash_whole(
        self, actions: FileActions, home: Path, tmp_path: Path, touch: Touch
    ) -> None:
        touch(home / "Proyectos" / "viejo" / "x.py", "1")

        actions.trash("~/Proyectos/viejo")

        assert (tmp_path / "trash/files/viejo/x.py").read_text() == "1"
        assert not (home / "Proyectos/viejo").exists()

    def test_protected_missing_and_blocked_items_are_refused(
        self, actions: FileActions, home: Path, touch: Touch
    ) -> None:
        (home / "Documentos").mkdir()
        touch(home / ".ssh" / "id_rsa")
        for target, message in (
            ("~/Documentos", "primer nivel"),
            ("~/no-existe", "No existe"),
            ("~/.ssh/id_rsa", "bloqueada"),
            ("/etc/hosts", "fuera de las carpetas permitidas"),
        ):
            with pytest.raises((PlanError, PolicyError), match=message):
                actions.trash(target)
        assert (home / ".ssh/id_rsa").exists()

    def test_a_trash_failure_leaves_the_file_and_no_orphan_info(
        self, actions: FileActions, home: Path, tmp_path: Path, touch: Touch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        touch(home / "a.txt")
        boom = lambda *a, **k: (_ for _ in ()).throw(OSError(errno.EXDEV, "x"))  # noqa: E731
        monkeypatch.setattr(os, "link", boom)
        monkeypatch.setattr(os, "rename", boom)

        with pytest.raises(PlanError, match="entre discos"):
            actions.trash("~/a.txt")

        assert (home / "a.txt").exists()
        assert list((tmp_path / "trash/info").iterdir()) == []


class TestUndo:
    def test_undo_a_move_puts_the_file_back_and_removes_the_folders_it_made(
        self, actions: FileActions, home: Path, touch: Touch
    ) -> None:
        touch(home / "a.txt", "A")
        actions.move("~/a.txt", "~/Nuevo/Sub/a.txt")

        result = actions.undo()

        assert result["kind"] == "move" and result["restored"] == "~/a.txt"
        assert (home / "a.txt").read_text() == "A" and not (home / "Nuevo").exists()

    def test_undo_a_trash_restores_the_file_and_cleans_the_info(
        self, actions: FileActions, home: Path, tmp_path: Path, touch: Touch
    ) -> None:
        touch(home / "Documentos" / "a.txt", "A")
        actions.trash("~/Documentos/a.txt")

        result = actions.undo()

        assert result["kind"] == "trash"
        assert (home / "Documentos/a.txt").read_text() == "A"
        assert list((tmp_path / "trash/info").iterdir()) == []
        assert list((tmp_path / "trash/files").iterdir()) == []

    def test_undo_recreates_a_parent_folder_that_disappeared(
        self, actions: FileActions, home: Path, touch: Touch
    ) -> None:
        touch(home / "Proyectos" / "app" / "notas.txt", "N")
        actions.trash("~/Proyectos/app/notas.txt")
        (home / "Proyectos" / "app").rmdir()

        actions.undo()

        assert (home / "Proyectos/app/notas.txt").read_text() == "N"

    def test_without_an_id_it_undoes_the_most_recent_action_first(
        self, policy: PathPolicy, home: Path, tmp_path: Path, touch: Touch
    ) -> None:
        clock = [time.time()]
        actions = FileActions(policy, tmp_path / "h", tmp_path / "t", now=lambda: clock[0])
        touch(home / "a.txt", "A")
        touch(home / "b.txt", "B")
        actions.trash("~/a.txt")
        clock[0] += 60
        actions.move("~/b.txt", "~/c.txt")

        assert actions.undo()["kind"] == "move"
        assert (home / "b.txt").exists() and not (home / "a.txt").exists()
        assert actions.undo()["kind"] == "trash"
        assert (home / "a.txt").exists()
        with pytest.raises(PlanError, match="No hay ninguna acción"):
            actions.undo()

    def test_an_action_cannot_be_undone_twice(
        self, actions: FileActions, home: Path, touch: Touch
    ) -> None:
        touch(home / "a.txt")
        action_id = actions.move("~/a.txt", "~/b.txt")["action_id"]
        actions.undo(action_id)

        with pytest.raises(PlanError, match="ya se deshizo"):
            actions.undo(action_id)

    def test_never_overwrites_what_took_the_original_place(
        self, actions: FileActions, home: Path, tmp_path: Path, touch: Touch
    ) -> None:
        touch(home / "a.txt", "viejo")
        actions.trash("~/a.txt")
        touch(home / "a.txt", "nuevo")

        with pytest.raises(PlanError, match="no lo piso"):
            actions.undo()

        assert (home / "a.txt").read_text() == "nuevo"
        assert (tmp_path / "trash/files/a.txt").read_text() == "viejo"  # still safe in the trash

    def test_a_file_that_is_no_longer_there(
        self, actions: FileActions, home: Path, tmp_path: Path, touch: Touch
    ) -> None:
        touch(home / "a.txt")
        actions.move("~/a.txt", "~/b.txt")
        (home / "b.txt").unlink()
        with pytest.raises(PlanError, match="Ya no está en su nueva ubicación"):
            actions.undo()

        touch(home / "c.txt")
        actions.trash("~/c.txt")
        (tmp_path / "trash/files/c.txt").unlink()
        with pytest.raises(PlanError):
            actions.undo()

    @pytest.mark.parametrize("bad", ["../../etc/passwd", "x", "20260101-000000-zzzzzz"])
    def test_invalid_ids(self, actions: FileActions, bad: str) -> None:
        with pytest.raises(PlanError, match="no válido"):
            actions.undo(bad)

    def test_unknown_id_and_nothing_to_undo(self, actions: FileActions) -> None:
        with pytest.raises(PlanError, match="No hay historial"):
            actions.undo("20260101-000000-abcdef")
        with pytest.raises(PlanError, match="No hay ninguna acción"):
            actions.undo()

    @pytest.mark.parametrize(
        "tamper",
        [
            lambda r, home: r.update(src="/etc/passwd"),
            lambda r, home: r.update(dst=str(home / ".ssh" / "x")),
            lambda r, home: r.update(created_dirs=["/etc"]),
            lambda r, home: r.update(kind="rm -rf"),
            lambda r, home: r.pop("src"),
        ],
    )
    def test_a_tampered_move_history_is_rejected(
        self, actions: FileActions, home: Path, tmp_path: Path, touch: Touch, tamper: Callable
    ) -> None:
        touch(home / "a.txt", "A")
        action_id = actions.move("~/a.txt", "~/b.txt")["action_id"]
        path = tmp_path / "history/files" / f"{action_id}.json"
        record = json.loads(path.read_text())
        tamper(record, home)
        path.write_text(json.dumps(record))

        with pytest.raises((PlanError, PolicyError)):
            actions.undo(action_id)
        assert (home / "b.txt").read_text() == "A"

    @pytest.mark.parametrize(
        "tamper",
        [
            lambda r, home: r.update(trashed_name="../../../etc/passwd"),
            lambda r, home: r.update(trashed_name=".."),
            lambda r, home: r.update(original="/etc/cron.d/x"),
            lambda r, home: r.update(original=str(home / ".ssh" / "authorized_keys")),
        ],
    )
    def test_a_tampered_trash_history_is_rejected(
        self, actions: FileActions, home: Path, tmp_path: Path, touch: Touch, tamper: Callable
    ) -> None:
        touch(home / "a.txt", "A")
        action_id = actions.trash("~/a.txt")["action_id"]
        path = tmp_path / "history/files" / f"{action_id}.json"
        record = json.loads(path.read_text())
        tamper(record, home)
        path.write_text(json.dumps(record))

        with pytest.raises((PlanError, PolicyError)):
            actions.undo(action_id)
        assert (tmp_path / "trash/files/a.txt").read_text() == "A"
        assert not (home / "a.txt").exists()

    def test_the_history_records_what_happened(
        self, actions: FileActions, home: Path, tmp_path: Path, touch: Touch
    ) -> None:
        touch(home / "a.txt")
        action_id = actions.move("~/a.txt", "~/b.txt")["action_id"]

        record = json.loads((tmp_path / "history/files" / f"{action_id}.json").read_text())

        assert record["kind"] == "move" and record["undone_at"] is None
        assert record["src"] == str(home / "a.txt") and record["dst"] == str(home / "b.txt")

class TestIdempotencyAndRecovery:
    def test_replayed_move_fails_safely_without_duplicate_or_overwrite(
        self, actions: FileActions, home: Path, touch: Touch
    ) -> None:
        touch(home / "Descargas" / "reporte.txt", "contenido original")
        first = actions.move("~/Descargas/reporte.txt", "~/Documentos/reporte.txt")
        recovered = FileActions(actions.policy, actions.history_dir.parent, actions.trash_dir)

        # A retry after a lost response must not create a second copy or overwrite.
        with pytest.raises(PlanError, match="No existe"):
            recovered.move("~/Descargas/reporte.txt", "~/Documentos/reporte.txt")
        assert not (home / "Descargas/reporte.txt").exists()
        assert (home / "Documentos/reporte.txt").read_text() == "contenido original"
        assert first["action_id"]

    def test_undo_recovers_persisted_action_after_recreating_file_actions(
        self, actions: FileActions, home: Path, touch: Touch
    ) -> None:
        touch(home / "Descargas" / "informe.txt", "datos")
        moved = actions.move("~/Descargas/informe.txt", "~/Documentos/informe.txt")

        restarted = FileActions(actions.policy, actions.history_dir.parent, actions.trash_dir)
        result = restarted.undo(moved["action_id"])

        assert result["restored"] == "~/Descargas/informe.txt"
        assert (home / "Descargas/informe.txt").read_text() == "datos"
        assert not (home / "Documentos/informe.txt").exists()
        with pytest.raises(PlanError, match="ya se deshizo"):
            restarted.undo(moved["action_id"])


class TestMoveContractAdapter:
    @pytest.mark.parametrize(
        "payload",
        [
            {"src": "~/Descargas/a.txt", "dst": "~/Documentos/a.txt"},
            {"source": "~/Descargas/a.txt", "destination": "~/Documentos/a.txt"},
            {"source_path": "~/Descargas/a.txt", "destination_path": "~/Documentos/a.txt"},
        ],
    )
    def test_move_from_payload_accepts_canonical_and_legacy_contracts(
        self,
        actions: FileActions,
        home: Path,
        touch: Touch,
        payload: dict[str, str],
    ) -> None:
        touch(home / "Descargas" / "a.txt", "hola")
        normalized = normalize_move_arguments(payload)
        assert normalized == {"src": "~/Descargas/a.txt", "dst": "~/Documentos/a.txt"}

        result = actions.move_from_payload(payload)
        assert result["moved"] == "~/Descargas/a.txt → ~/Documentos/a.txt"
        assert (home / "Documentos" / "a.txt").read_text() == "hola"

    def test_move_adapter_rejects_conflicting_or_unknown_arguments(self) -> None:
        with pytest.raises(PlanError, match="contradictorios"):
            normalize_move_arguments({"src": "~/a", "source": "~/b", "dst": "~/c"})
        with pytest.raises(PlanError, match="no reconocidos"):
            normalize_move_arguments({"src": "~/a", "dst": "~/b", "extra": "x"})
