"""Tests for the 17-step academic migration pipeline, Inbox report, partial updates, and undo."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from mcp_pc_control.academic import MAX_SCAN_FILES, AcademicOrganizer
from mcp_pc_control.errors import PlanError, PolicyError
from mcp_pc_control.fsutil import move_no_clobber, read_json
from mcp_pc_control.policy import PathPolicy


def _make_docx(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", xml)
    return path


def _make_pptx(path: Path, slide_text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        f"<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>{slide_text}</a:t></a:r>"
        "</a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("ppt/slides/slide1.xml", xml)
    return path


def _build_vitaos(home: Path) -> Path:
    vitaos = home / "Documentos" / "VitaOS"
    for rel in (
        "01 Inbox",
        "03 Projects/12 IoT Developer",
        "04 Estudios/Ingeniería en Sistemas Computacionales/C1/Álgebra Superior",
        "04 Estudios/Ingeniería en Sistemas Computacionales/C1/Programación",
        "04 Estudios/Cursos/Curso de Python",
        "04 Estudios/IQ Academy/Introducción al Trading",
        "05 References",
    ):
        (vitaos / rel).mkdir(parents=True, exist_ok=True)
    (vitaos / "03 Projects/Project - Troko.md").write_text("# Troko\n", encoding="utf-8")
    return vitaos


def test_academic_full_pipeline_classification_update_apply_report_and_undo(
    home: Path, policy: PathPolicy, tmp_path: Path
) -> None:
    vitaos = _build_vitaos(home)
    docs = home / "Documentos"
    downloads = home / "Descargas"
    downloads.mkdir(parents=True, exist_ok=True)

    # Clear academic materials across DOCX, PPTX, MD, and PY
    _make_docx(docs / "Ejercicios_Algebra_Superior.docx", "Matrices y determinantes Álgebra Superior")
    _make_pptx(downloads / "Trading_Soportes_Resistencias.pptx", "IQ Academy Introducción al Trading")
    (downloads / "IoT_Sensor_Notas.md").write_text(
        "# Notas IoT Developer MQTT ESP32", encoding="utf-8"
    )
    # Python script without unambiguous destination: MUST NOT default to Ingeniería en Sistemas
    (downloads / "decoradores.py").write_text(
        "def log_calls(fn):\n    return fn\n", encoding="utf-8"
    )
    # Exact SHA-256 duplicate against existing file in VitaOS
    existing_ref = vitaos / "05 References" / "Guia_APA.md"
    existing_ref.write_text("Normas APA séptima edición", encoding="utf-8")
    (downloads / "Guia_APA_copia.md").write_text("Normas APA séptima edición", encoding="utf-8")
    # Filename collision in destination
    (vitaos / "04 Estudios/Cursos/Curso de Python" / "Resumen_Curso_Python.md").write_text(
        "Version vieja", encoding="utf-8"
    )
    (downloads / "Resumen_Curso_Python.md").write_text("Version nueva", encoding="utf-8")

    organizer = AcademicOrganizer(policy, tmp_path / "staging", tmp_path / "history")
    proposal = organizer.propose(
        sources=["~/Documentos", "~/Descargas"],
        vitaos_path="~/Documentos/VitaOS",
    )

    plan_id = proposal["plan_id"]
    assert proposal["needs_clarification"] is True
    assert any(item["filename"] == "decoradores.py" for item in proposal["ambiguous"])
    assert any(item["filename"] == "Guia_APA_copia.md" for item in proposal["duplicates"])
    assert any(item["filename"] == "Resumen_Curso_Python.md" for item in proposal["conflicts"])

    planned_by_name = {item["filename"]: item for item in proposal["planned_moves"]}
    assert "Ejercicios_Algebra_Superior.docx" in planned_by_name
    assert (
        "Álgebra Superior" in planned_by_name["Ejercicios_Algebra_Superior.docx"]["destination_rel"]
    )
    assert "Trading_Soportes_Resistencias.pptx" in planned_by_name
    assert (
        "IQ Academy" in planned_by_name["Trading_Soportes_Resistencias.pptx"]["destination_rel"]
    )

    # Partial correction: user specifies Curso de Python for decoradores.py, keeping other planned items intact
    updated = organizer.update(
        plan_id,
        [
            {
                "filename": "decoradores.py",
                "destination": "04 Estudios/Cursos/Curso de Python",
            }
        ],
    )
    assert updated["needs_clarification"] is False
    assert updated["updated_items"]
    updated_planned = {item["filename"]: item for item in updated["planned_moves"]}
    assert updated_planned["decoradores.py"]["destination_rel"] == "04 Estudios/Cursos/Curso de Python"
    assert "Ejercicios_Algebra_Superior.docx" in updated_planned

    # Apply moves, verify SHA-256 + 14-section Markdown Inbox report
    applied = organizer.apply(plan_id)
    assert applied["ok"] is True
    assert applied["moved"] == 4
    assert applied["duplicates"] == 1
    assert applied["conflicts"] == 1
    assert applied["can_undo"] is True

    moved_py = vitaos / "04 Estudios/Cursos/Curso de Python/decoradores.py"
    assert moved_py.is_file()
    assert not (downloads / "decoradores.py").exists()

    # Check report exists inside 01 Inbox/ and includes verified quantitative counts & sections
    report_rel = applied["report_path"].removeprefix("~/Documentos/VitaOS/")
    report_file = vitaos / report_rel
    assert report_file.is_file()
    report_text = report_file.read_text(encoding="utf-8")
    for heading in (
        "Carpetas examinadas",
        "Resumen cuantitativo",
        "Origen, destino y motivo de clasificación",
        "Duplicados",
        "Conflictos",
        "Errores",
        "Operaciones recuperables",
    ):
        assert heading in report_text
    assert f"apply_academic_migration` / `undo_academic_migration` (plan `{plan_id}`)" in report_text or plan_id in report_text

    # Undo restores every moved file safely
    undone = organizer.undo(plan_id)
    assert undone["ok"] is True
    assert undone["restored"] == 4
    assert (downloads / "decoradores.py").is_file()
    assert not moved_py.exists()


def test_academic_discard_and_blocked_paths(home: Path, policy: PathPolicy, tmp_path: Path) -> None:
    _build_vitaos(home)
    downloads = home / "Descargas"
    downloads.mkdir(parents=True, exist_ok=True)
    (downloads / "apunte_algo.md").write_text("# Apuntes", encoding="utf-8")

    organizer = AcademicOrganizer(policy, tmp_path / "staging", tmp_path / "history")
    proposal = organizer.propose(sources=["~/Descargas"], vitaos_path="~/Documentos/VitaOS")
    plan_id = proposal["plan_id"]
    res = organizer.discard(plan_id)
    assert res["discarded"] is True

    with pytest.raises(PlanError):
        organizer.apply(plan_id)

    with pytest.raises((PolicyError, PlanError)):
        organizer.propose(sources=["/etc"], vitaos_path="~/Documentos/VitaOS")


def test_academic_apply_interruption_recovery_and_resume(
    home: Path, policy: PathPolicy, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vitaos = _build_vitaos(home)
    downloads = home / "Descargas"
    downloads.mkdir(parents=True, exist_ok=True)
    for idx in (1, 2, 3):
        (downloads / f"Algebra_Tema_{idx}.md").write_text(
            f"# Álgebra Superior tema {idx}", encoding="utf-8"
        )

    organizer = AcademicOrganizer(policy, tmp_path / "staging", tmp_path / "history")
    proposal = organizer.propose(sources=["~/Descargas"], vitaos_path="~/Documentos/VitaOS")
    plan_id = proposal["plan_id"]
    assert proposal["planned_count"] == 3

    # Case 1: Simulate power crash RIGHT AFTER moving file 1, and DURING file 2 (file 2 moved on disk,
    # process dies before updating file 2 status to 'moved').
    call_num = 0
    real_move = move_no_clobber

    def crashing_move(src: Path, dst: Path) -> None:
        nonlocal call_num
        call_num += 1
        real_move(src, dst)
        if call_num == 2:
            raise RuntimeError("simulación de corte inesperado")

    monkeypatch.setattr("mcp_pc_control.academic.move_no_clobber", crashing_move)
    with pytest.raises(RuntimeError, match="corte inesperado"):
        organizer.apply(plan_id)

    # Durable per-move history MUST exist immediately after interruption
    hist_path = organizer._history(plan_id)
    assert hist_path.is_file()
    raw_hist = json.loads(hist_path.read_text(encoding="utf-8"))
    assert raw_hist["status"] == "running"
    statuses = [m["status"] for m in raw_hist["moves"]]
    assert statuses == ["moved", "moving", "pending"]

    # Case 2: Also verify interruption BEFORE moving file 3 leaves file 3 as pending cleanly
    # Reconcile via recover(): item 2 (already moved on disk with matching SHA-256) becomes 'moved',
    # item 3 stays 'pending', NO file is duplicated.
    recovered = organizer.recover(plan_id)
    assert recovered["moved"] == 2
    assert recovered["pending"] == 1
    assert recovered["uncertain"] == 0
    assert recovered["can_resume"] is True
    assert recovered["can_undo"] is True

    # Restore real move_no_clobber and verify interruption DURING apply doesn't duplicate item 1 or 2
    # while simulating a pre-move failure on item 3 first, then resuming to completion.
    def fail_before_move(src: Path, dst: Path) -> None:
        raise OSError("disco desconectado temporalmente")

    monkeypatch.setattr("mcp_pc_control.academic.move_no_clobber", fail_before_move)
    partial_resume = organizer.apply(plan_id)
    assert partial_resume["moved"] == 2
    assert len(partial_resume["errors"]) == 1

    # Can undo the 2 verified moved files cleanly even on an interrupted/partial plan
    monkeypatch.setattr("mcp_pc_control.academic.move_no_clobber", real_move)
    undone = organizer.undo(plan_id)
    assert undone["restored"] == 2
    assert undone["partial"] is False
    assert undone["undone_at"] is not None
    assert (downloads / "Algebra_Tema_1.md").is_file()
    assert (downloads / "Algebra_Tema_2.md").is_file()
    assert (downloads / "Algebra_Tema_3.md").is_file()

    # Now test clean end-to-end crash + resume without failing item 3
    monkeypatch.setattr("mcp_pc_control.academic.move_no_clobber", real_move)
    proposal2 = organizer.propose(sources=["~/Descargas"], vitaos_path="~/Documentos/VitaOS")
    plan2 = proposal2["plan_id"]
    call_num = 0
    monkeypatch.setattr("mcp_pc_control.academic.move_no_clobber", crashing_move)
    with pytest.raises(RuntimeError, match="corte inesperado"):
        organizer.apply(plan2)
    monkeypatch.setattr("mcp_pc_control.academic.move_no_clobber", real_move)
    resumed = organizer.apply(plan2)
    assert resumed["ok"] is True
    assert resumed["moved"] == 3
    assert resumed["uncertain"] == 0
    assert (
        vitaos
        / "04 Estudios/Ingeniería en Sistemas Computacionales/C1/Álgebra Superior/Algebra_Tema_3.md"
    ).is_file()


def test_academic_apply_detects_uncertain_when_both_src_and_dst_exist(
    home: Path, policy: PathPolicy, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vitaos = _build_vitaos(home)
    downloads = home / "Descargas"
    downloads.mkdir(parents=True, exist_ok=True)
    src = downloads / "Algebra_Dual.md"
    src.write_text("# Álgebra Superior dual", encoding="utf-8")

    organizer = AcademicOrganizer(policy, tmp_path / "staging", tmp_path / "history")
    proposal = organizer.propose(sources=["~/Descargas"], vitaos_path="~/Documentos/VitaOS")
    plan_id = proposal["plan_id"]

    # Simulate broken atomic replace leaving both src and dst present on disk
    def partial_move_bug(s: Path, d: Path) -> None:
        d.write_bytes(s.read_bytes())

    monkeypatch.setattr("mcp_pc_control.academic.move_no_clobber", partial_move_bug)
    res = organizer.apply(plan_id)
    assert res["moved"] == 0
    assert res["uncertain"] == 1
    assert res["status"] == "partial"

    report_file = vitaos / res["report_path"].removeprefix("~/Documentos/VitaOS/")
    text = report_file.read_text(encoding="utf-8")
    assert "[INCIERTO]" in text
    assert "Ningún archivo fue movido." in text


def test_academic_undo_partial_conflict_does_not_set_undone_at_and_allows_retry(
    home: Path, policy: PathPolicy, tmp_path: Path
) -> None:
    _build_vitaos(home)
    downloads = home / "Descargas"
    downloads.mkdir(parents=True, exist_ok=True)
    for idx in (1, 2, 3):
        (downloads / f"Algebra_Undo_{idx}.md").write_text(
            f"# Álgebra Superior undo {idx}", encoding="utf-8"
        )

    organizer = AcademicOrganizer(policy, tmp_path / "staging", tmp_path / "history")
    proposal = organizer.propose(sources=["~/Descargas"], vitaos_path="~/Documentos/VitaOS")
    plan_id = proposal["plan_id"]
    applied = organizer.apply(plan_id)
    assert applied["moved"] == 3

    # Put a blocker at item 1's original source location so undo cannot overwrite it
    blocker = downloads / "Algebra_Undo_1.md"
    blocker.write_text("archivo nuevo creado por el usuario", encoding="utf-8")

    partial_undo = organizer.undo(plan_id)
    assert partial_undo["restored"] == 2
    assert partial_undo["pending_restore"] == 1
    assert partial_undo["partial"] is True
    assert partial_undo["undone_at"] is None
    assert len(partial_undo["conflicts"]) == 1
    assert partial_undo["conflicts"][0]["file"] == "Algebra_Undo_1.md"
    assert blocker.read_text(encoding="utf-8") == "archivo nuevo creado por el usuario"

    hist = read_json(organizer._history(plan_id))
    assert hist["undone_at"] is None
    assert hist["undo_state"] == "partial"

    # Remove blocker and retry undo -> only restores the 1 pending file, keeps others idempotent
    blocker.unlink()
    retried = organizer.undo(plan_id)
    assert retried["restored"] == 1
    assert retried["already_restored"] == 2
    assert retried["pending_restore"] == 0
    assert retried["partial"] is False
    assert retried["undone_at"] is not None
    assert blocker.read_text(encoding="utf-8") == "# Álgebra Superior undo 1"

    # Idempotent: cannot undo again once completed
    with pytest.raises(PlanError, match="ya se deshizo"):
        organizer.undo(plan_id)


def test_academic_undo_interrupted_mid_restore_recovers_safely(
    home: Path, policy: PathPolicy, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _build_vitaos(home)
    downloads = home / "Descargas"
    downloads.mkdir(parents=True, exist_ok=True)
    for idx in (1, 2):
        (downloads / f"Algebra_CrashUndo_{idx}.md").write_text(
            f"# Álgebra Superior crash undo {idx}", encoding="utf-8"
        )
    organizer = AcademicOrganizer(policy, tmp_path / "staging", tmp_path / "history")
    proposal = organizer.propose(sources=["~/Descargas"], vitaos_path="~/Documentos/VitaOS")
    plan_id = proposal["plan_id"]
    organizer.apply(plan_id)

    real_move = move_no_clobber
    calls = 0

    def crash_on_first_undo(s: Path, d: Path) -> None:
        nonlocal calls
        calls += 1
        real_move(s, d)
        if calls == 1:
            raise RuntimeError("interrupción durante undo")

    monkeypatch.setattr("mcp_pc_control.academic.move_no_clobber", crash_on_first_undo)
    with pytest.raises(RuntimeError, match="interrupción durante undo"):
        organizer.undo(plan_id)

    hist = read_json(organizer._history(plan_id))
    assert hist["undone_at"] is None
    assert any(m["undo_status"] == "restoring" for m in hist["moves"])

    monkeypatch.setattr("mcp_pc_control.academic.move_no_clobber", real_move)
    reconciled = organizer.undo(plan_id)
    assert reconciled["already_restored"] == 1
    assert reconciled["restored"] == 1
    assert reconciled["pending_restore"] == 0
    assert reconciled["undone_at"] is not None
    assert (downloads / "Algebra_CrashUndo_1.md").is_file()
    assert (downloads / "Algebra_CrashUndo_2.md").is_file()


def test_academic_propose_detects_incomplete_inventory_above_max_scan_files_and_paginates(
    home: Path, policy: PathPolicy, tmp_path: Path
) -> None:
    _build_vitaos(home)
    downloads = home / "Descargas"
    downloads.mkdir(parents=True, exist_ok=True)
    # Use tiny non-academic .jpg files past MAX_SCAN_FILES so propose inspects 2005 real files fast
    # while mixing unique academic .md files in batch 2 to prove cursor continuation processes the remainder.
    for idx in range(MAX_SCAN_FILES):
        (downloads / f"f_{idx:04d}.jpg").write_bytes(b"0")
    for idx in range(5):
        (downloads / f"z_Algebra_{idx}.md").write_text(
            f"# Álgebra Superior tema {idx}", encoding="utf-8"
        )

    organizer = AcademicOrganizer(policy, tmp_path / "staging", tmp_path / "history")
    batch1 = organizer.propose(sources=["~/Descargas"], vitaos_path="~/Documentos/VitaOS")
    assert batch1["scanned_files"] == MAX_SCAN_FILES
    assert batch1["inventory_status"] == "incomplete"
    assert batch1["incomplete_inventory"] is True
    assert batch1["has_more"] is True
    assert batch1["pending_files_remaining"] is True
    assert isinstance(batch1["next_cursor"], str) and batch1["next_cursor"]
    assert "INCOMPLETO" in batch1["inventory_warning"]
    assert "INCOMPLETO" in batch1["note"]

    batch2 = organizer.propose(
        sources=["~/Descargas"],
        vitaos_path="~/Documentos/VitaOS",
        cursor=batch1["next_cursor"],
    )
    assert batch2["scanned_files"] == 5
    assert batch2["cumulative_scanned"] == MAX_SCAN_FILES + 5
    assert batch2["inventory_status"] == "complete"
    assert batch2["incomplete_inventory"] is False
    assert batch2["has_more"] is False
    assert batch2["pending_files_remaining"] is False
    assert batch2["next_cursor"] is None
    assert batch2["planned_count"] == 5

    # Tampered/mismatched cursor is rejected safely
    with pytest.raises(PlanError, match="Cursor"):
        organizer.propose(
            sources=["~/Descargas"], vitaos_path="~/Documentos/VitaOS", cursor="bad-cursor!"
        )
    with pytest.raises(PlanError, match="otra búsqueda"):
        organizer.propose(
            sources=["~/Documentos"],
            vitaos_path="~/Documentos/VitaOS",
            cursor=batch1["next_cursor"],
        )

    # Exact MAX_SCAN_FILES count must report complete (no false positive at exact limit)
    for idx in range(5):
        (downloads / f"z_Algebra_{idx}.md").unlink()
    exact = organizer.propose(sources=["~/Descargas"], vitaos_path="~/Documentos/VitaOS")
    assert exact["scanned_files"] == MAX_SCAN_FILES
    assert exact["incomplete_inventory"] is False
    assert exact["has_more"] is False
    assert exact["next_cursor"] is None


def test_inventory_cursor_hmac_rejects_tampering_and_survives_restart(
    home: Path, policy: PathPolicy, tmp_path: Path
) -> None:
    vitaos = _build_vitaos(home)
    downloads = home / "Descargas"
    downloads.mkdir(exist_ok=True)
    for index in range(MAX_SCAN_FILES + 1):
        (downloads / f"Notas_{index:04d}.md").write_text("contenido", encoding="utf-8")

    organizer = AcademicOrganizer(policy, tmp_path / "staging", tmp_path / "history")
    source_dirs = [downloads]
    first = organizer._scan_sources(
        source_dirs, vitaos, recursive=True, max_scan_files=MAX_SCAN_FILES
    )
    cursor = first["next_cursor"]
    assert isinstance(cursor, str) and "." in cursor

    restarted = AcademicOrganizer(policy, tmp_path / "staging", tmp_path / "history")
    second = restarted._scan_sources(
        source_dirs, vitaos, recursive=True, cursor=cursor, max_scan_files=MAX_SCAN_FILES
    )
    assert second["cumulative_scanned"] > first["cumulative_scanned"]

    payload, signature = cursor.split(".", 1)
    tampered = payload[:-1] + ("A" if payload[-1] != "A" else "B") + "." + signature
    with pytest.raises(PlanError, match="Firma"):
        restarted._scan_sources(
            source_dirs, vitaos, recursive=True, cursor=tampered, max_scan_files=MAX_SCAN_FILES
        )


def test_failed_academic_move_can_be_retried_with_same_plan(
    home: Path, policy: PathPolicy, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mcp_pc_control.academic as academic_module

    vitaos = _build_vitaos(home)
    downloads = home / "Descargas"
    downloads.mkdir(exist_ok=True)
    source = downloads / "IoT_Sensor_Notas.md"
    source.write_text("ESP32 MQTT IoT Developer", encoding="utf-8")

    organizer = AcademicOrganizer(policy, tmp_path / "staging", tmp_path / "history")
    proposal = organizer.propose(
        sources=["~/Descargas"], vitaos_path="~/Documentos/VitaOS"
    )
    plan_id = proposal["plan_id"]
    real_move = academic_module.move_no_clobber
    calls = 0

    def fail_once(src: Path, dst: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise PermissionError("bloqueo temporal")
        real_move(src, dst)

    monkeypatch.setattr(academic_module, "move_no_clobber", fail_once)
    first = organizer.apply(plan_id)
    assert first["errors"]
    assert organizer._staged(plan_id).is_file()
    assert source.is_file()

    second = organizer.apply(plan_id)
    assert second["moved"] == 1
    assert not second["errors"]
    assert not organizer._staged(plan_id).exists()
    assert not source.exists()
