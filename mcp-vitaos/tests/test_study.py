import os
import time
from datetime import date
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
import respx
from pydantic import ValidationError

from mcp_vitaos.config import Settings
from mcp_vitaos.models.study import (
    ConfirmStudyRecordInput,
    DiscardStudyRecordInput,
    StudyRecordInput,
    StudyRecordsListInput,
    StudySessionInput,
)
from mcp_vitaos.obsidian_client import ObsidianClient
from mcp_vitaos.tools.study import (
    _active_sessions,
    cleanup_stale_records,
    confirm_study_record,
    discard_study_record,
    list_study_records,
    save_study_record,
    start_study_session,
)


@pytest.mark.asyncio
async def test_start_study_session() -> None:
    inp = StudySessionInput(subject="Algebra superior", duration_minutes=30)
    session = await start_study_session(inp)

    assert session.subject == "Algebra superior"
    assert session.duration_minutes == 30
    assert len(session.session_id) == 12
    assert session.started_at < session.ends_at
    assert session.session_id in _active_sessions


@pytest.mark.asyncio
async def test_save_study_record_creates_staged_draft(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
    sample_settings: Settings,
) -> None:
    client, respx_mock = mock_client
    today = date.today().isoformat()

    # Mock VitaOS Config.md
    config_content = """---
type: vitaos-config
current_period: C1
---
# VitaOS Config
"""
    quoted_config = quote("00 System/VitaOS Config.md", safe="/")
    respx_mock.get(f"/vault/{quoted_config}").mock(
        return_value=httpx.Response(200, text=config_content)
    )

    # Start session first to test session linking
    session = await start_study_session(StudySessionInput(subject="Algebra superior"))
    assert session.session_id in _active_sessions

    inp = StudyRecordInput(
        subject="Algebra superior",
        hours=0.75,
        difficulty=6,
        performance=80,
        activity="Ejercicios del capítulo 3",
        result="Completé 15 de 20 ejercicios",
        understood="Factorización básica",
        not_understood="Factorización de trinomios complejos",
        next_step="Revisar trinomios con profesor",
        session_id=session.session_id,
    )

    draft = await save_study_record(inp, sample_settings, client)

    # Verify session was cleared
    assert session.session_id not in _active_sessions

    # Verify staged file was created
    staged_file = Path(draft.staging_path)
    assert staged_file.exists()
    assert draft.filename == f"Record - Estudio Algebra superior {today}.md"
    expected_draft_path = (
        f"04 Estudios/Mecatrónica/C1/Algebra superior/{draft.filename}"
    )
    assert draft.target_vault_path == expected_draft_path

    staged_text = staged_file.read_text(encoding="utf-8")
    assert "type: study-record" in staged_text
    assert f"date: '{today}'" in staged_text or f"date: {today}" in staged_text
    assert "study: Mecatrónica" in staged_text
    assert "period: C1" in staged_text
    assert "subject: Algebra superior" in staged_text
    assert "hours: 0.75" in staged_text
    assert "difficulty: 6" in staged_text
    assert "performance: 80" in staged_text
    assert "life_area: Educación" in staged_text

    assert f"# Record — Estudio Algebra superior — {today}" in staged_text
    assert "## Actividad\nEjercicios del capítulo 3" in staged_text
    assert "## Resultado\nCompleté 15 de 20 ejercicios" in staged_text
    assert "## Qué entendí\nFactorización básica" in staged_text
    assert "## Qué no entendí\nFactorización de trinomios complejos" in staged_text
    assert "## Siguiente paso\nRevisar trinomios con profesor" in staged_text


@pytest.mark.asyncio
async def test_confirm_study_record_moves_file_and_deletes_staging(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
    sample_settings: Settings,
    staging_dir: Path,
) -> None:
    client, respx_mock = mock_client
    records_dir = staging_dir / "study_records"
    records_dir.mkdir(parents=True, exist_ok=True)

    today = date.today().isoformat()
    filename = f"Record - Estudio Fisica 1 {today}.md"
    staged_file = records_dir / filename

    content = f"""---
type: study-record
date: {today}
study: Mecatrónica
period: C1
subject: Fisica 1
hours: 1.5
difficulty: 5
performance: 85
life_area: Educación
---
# Record — Estudio Fisica 1 — {today}
## Actividad
Leyes de Newton
"""
    staged_file.write_text(content, encoding="utf-8")

    expected_vault_path = (
        f"04 Estudios/Mecatrónica/C1/Fisica 1/{filename}"
    )
    quoted = quote(expected_vault_path, safe="/")
    route = respx_mock.put(f"/vault/{quoted}").mock(return_value=httpx.Response(204))

    inp = ConfirmStudyRecordInput(staging_path=str(staged_file))
    confirmed = await confirm_study_record(inp, sample_settings, client)

    assert confirmed.status == "confirmed"
    assert confirmed.final_path == expected_vault_path
    assert route.called
    assert not staged_file.exists()


@pytest.mark.asyncio
async def test_confirm_study_record_fails_if_staged_file_missing(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
    sample_settings: Settings,
    staging_dir: Path,
) -> None:
    client, _ = mock_client
    records_dir = staging_dir / "study_records"
    records_dir.mkdir(parents=True, exist_ok=True)
    missing_inside = records_dir / "missing.md"

    with pytest.raises(ValueError, match="outside the authorized"):
        await confirm_study_record(
            ConfirmStudyRecordInput(staging_path="/nonexistent/path/record.md"),
            sample_settings,
            client,
        )

    with pytest.raises(ValueError, match="staged file not found"):
        await confirm_study_record(
            ConfirmStudyRecordInput(staging_path=str(missing_inside)),
            sample_settings,
            client,
        )


def test_study_record_input_validation() -> None:
    # Difficulty out of bounds
    with pytest.raises(ValidationError):
        StudyRecordInput(
            subject="Algebra",
            hours=1.0,
            difficulty=0,  # ge=1
            performance=80,
        )

    with pytest.raises(ValidationError):
        StudyRecordInput(
            subject="Algebra",
            hours=1.0,
            difficulty=11,  # le=10
            performance=80,
        )

    # Performance out of bounds
    with pytest.raises(ValidationError):
        StudyRecordInput(
            subject="Algebra",
            hours=1.0,
            difficulty=5,
            performance=-1,  # ge=0
        )

    with pytest.raises(ValidationError):
        StudyRecordInput(
            subject="Algebra",
            hours=1.0,
            difficulty=5,
            performance=101,  # le=100
        )


@pytest.mark.asyncio
async def test_discard_study_record_success(
    sample_settings: Settings,
    staging_dir: Path,
) -> None:
    records_dir = staging_dir / "study_records"
    records_dir.mkdir(parents=True, exist_ok=True)
    staged_file = records_dir / "Record - Discard Test.md"
    staged_file.write_text("temporary draft", encoding="utf-8")
    assert staged_file.exists()

    inp = DiscardStudyRecordInput(staging_path=str(staged_file))
    result = await discard_study_record(inp, sample_settings)

    assert result.status == "discarded"
    assert result.staging_path == str(staged_file.resolve())
    assert not staged_file.exists()


@pytest.mark.asyncio
async def test_discard_study_record_fails_if_staged_file_missing(
    sample_settings: Settings,
    staging_dir: Path,
) -> None:
    records_dir = staging_dir / "study_records"
    records_dir.mkdir(parents=True, exist_ok=True)
    missing_inside = records_dir / "missing.md"

    with pytest.raises(ValueError, match="outside the authorized"):
        await discard_study_record(
            DiscardStudyRecordInput(staging_path="/nonexistent/draft.md"),
            sample_settings,
        )

    with pytest.raises(ValueError, match="staged file not found"):
        await discard_study_record(
            DiscardStudyRecordInput(staging_path=str(missing_inside)),
            sample_settings,
        )


def test_cleanup_stale_records(tmp_path: Path) -> None:
    records_dir = tmp_path / "study_records"
    records_dir.mkdir(parents=True, exist_ok=True)

    old_file = records_dir / "old_record.md"
    old_file.write_text("old", encoding="utf-8")
    # Set mtime to 25 hours ago
    past_time = time.time() - (25 * 3600)
    os.utime(old_file, (past_time, past_time))

    new_file = records_dir / "new_record.md"
    new_file.write_text("new", encoding="utf-8")

    cleaned = cleanup_stale_records(records_dir, max_age_hours=24)
    assert str(old_file) in cleaned
    assert not old_file.exists()
    assert new_file.exists()


@pytest.mark.asyncio
async def test_save_study_record_triggers_cleanup(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
    sample_settings: Settings,
    staging_dir: Path,
) -> None:
    client, respx_mock = mock_client
    records_dir = staging_dir / "study_records"
    records_dir.mkdir(parents=True, exist_ok=True)

    old_file = records_dir / "old_staged_draft.md"
    old_file.write_text("old draft", encoding="utf-8")
    past_time = time.time() - (26 * 3600)
    os.utime(old_file, (past_time, past_time))

    config_content = "---\ncurrent_period: C1\n---\n"
    quoted_config = quote("00 System/VitaOS Config.md", safe="/")
    respx_mock.get(f"/vault/{quoted_config}").mock(
        return_value=httpx.Response(200, text=config_content)
    )

    inp = StudyRecordInput(
        subject="Algebra superior",
        hours=1.0,
        difficulty=5,
        performance=90,
    )

    draft = await save_study_record(inp, sample_settings, client)
    assert Path(draft.staging_path).exists()
    assert not old_file.exists()



@pytest.mark.asyncio
async def test_save_study_record_never_overwrites_an_existing_same_day_draft(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
    sample_settings: Settings,
    staging_dir: Path,
) -> None:
    client, respx_mock = mock_client
    quoted_config = quote("00 System/VitaOS Config.md", safe="/")
    respx_mock.get(f"/vault/{quoted_config}").mock(
        return_value=httpx.Response(200, text="---\ncurrent_period: C1\n---\n")
    )
    inp = StudyRecordInput(
        subject="Algebra superior",
        hours=1.0,
        difficulty=5,
        performance=90,
        activity="Primer borrador",
    )

    first = await save_study_record(inp, sample_settings, client)
    second = await save_study_record(
        inp.model_copy(update={"activity": "Segundo borrador"}), sample_settings, client
    )

    assert first.filename != second.filename
    first_content = Path(first.staging_path).read_text(encoding="utf-8")
    second_content = Path(second.staging_path).read_text(encoding="utf-8")
    assert "Primer borrador" in first_content
    assert "Segundo borrador" in second_content


@pytest.mark.asyncio
async def test_list_study_records_filters_and_aggregates(
    mock_client: tuple[ObsidianClient, respx.MockRouter],
) -> None:
    client, respx_mock = mock_client
    _active_sessions.clear()
    respx_mock.get("/vault/04%20Estudios/").mock(
        return_value=httpx.Response(200, json={"files": ["C1/"]})
    )
    respx_mock.get("/vault/04%20Estudios/C1/").mock(
        return_value=httpx.Response(
            200,
            json={"files": ["Record - 2026-12-01.md", "Record - 2026-12-02.md"]},
        )
    )
    rec1 = quote("04 Estudios/C1/Record - 2026-12-01.md", safe="/")
    rec2 = quote("04 Estudios/C1/Record - 2026-12-02.md", safe="/")
    respx_mock.get(f"/vault/{rec1}").mock(
        return_value=httpx.Response(
            200,
            text=(
                "---\ntype: study-record\ndate: 2026-12-01\n"
                "study: Ing Sistemas\nperiod: C1\nsubject: Álgebra Superior\n"
                "hours: 2.0\ndifficulty: 6\nperformance: 85\n---\n"
            ),
        )
    )
    respx_mock.get(f"/vault/{rec2}").mock(
        return_value=httpx.Response(
            200,
            text=(
                "---\ntype: study-record\ndate: 2026-12-02\n"
                "study: Curso\nperiod: C1\nsubject: Física\n"
                "hours: 1.5\ndifficulty: 8\nperformance: 90\n---\n"
            ),
        )
    )

    res = await list_study_records(StudyRecordsListInput(subject="Algebra"), client)
    assert res.count == 1
    assert res.total_hours == 2.0
    assert res.avg_difficulty == 6.0
    assert res.avg_performance == 85.0
    assert res.records[0].subject == "Álgebra Superior"
