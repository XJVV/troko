from datetime import date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from mcp_vitaos.config import Settings
from mcp_vitaos.models.common import ObsidianAPIError, VitaOSToolError
from mcp_vitaos.models.study import (
    ConfirmStudyRecordInput,
    DiscardStudyRecordInput,
    StudyRecordConfirmed,
    StudyRecordDiscarded,
    StudyRecordDraft,
    StudyRecordInput,
    StudySessionInput,
    StudySessionResult,
)
from mcp_vitaos.obsidian_client import ObsidianClient
from mcp_vitaos.utils.frontmatter import build_note, parse_frontmatter

_active_sessions: dict[str, StudySessionResult] = {}


async def start_study_session(input: StudySessionInput) -> StudySessionResult:
    """Start a timed study session and return tracking metadata."""
    session_id = uuid4().hex[:12]
    now = datetime.now()
    ends = now + timedelta(minutes=input.duration_minutes)

    result = StudySessionResult(
        session_id=session_id,
        subject=input.subject,
        started_at=now.isoformat(),
        ends_at=ends.isoformat(),
        duration_minutes=input.duration_minutes,
    )
    _active_sessions[session_id] = result
    return result


async def get_current_period(client: ObsidianClient) -> str:
    """Read current academic period from 00 System/VitaOS Config.md."""
    try:
        content = await client.read_file("00 System/VitaOS Config.md")
        frontmatter, _ = parse_frontmatter(content)
        period = frontmatter.get("current_period")
        if period:
            return str(period).strip()
    except ObsidianAPIError:
        pass
    return "C1"


def cleanup_stale_records(records_dir: Path, max_age_hours: int = 24) -> list[str]:
    """Remove staged draft records older than max_age_hours."""
    if not records_dir.exists():
        return []
    now = datetime.now().timestamp()
    max_age_seconds = max_age_hours * 3600
    cleaned: list[str] = []
    for file_path in records_dir.glob("*.md"):
        if file_path.is_file():
            try:
                mtime = file_path.stat().st_mtime
                if now - mtime > max_age_seconds:
                    file_path.unlink()
                    cleaned.append(str(file_path))
            except OSError:
                pass
    return cleaned


async def save_study_record(
    input: StudyRecordInput,
    settings: Settings,
    client: ObsidianClient,
) -> StudyRecordDraft:
    """Create a draft study record in staging area requiring explicit user confirmation."""
    current_period = await get_current_period(client)
    today = date.today().isoformat()
    study_program = "Ingeniería en Sistemas Computacionales"

    frontmatter = {
        "type": "study-record",
        "date": today,
        "study": study_program,
        "period": current_period,
        "subject": input.subject,
        "hours": input.hours,
        "difficulty": input.difficulty,
        "performance": input.performance,
        "life_area": "Educación",
    }

    body_lines = [
        f"# Record — Estudio {input.subject} — {today}",
        "",
        "## Actividad",
        input.activity.strip() if input.activity else "",
        "",
        "## Resultado",
        input.result.strip() if input.result else "",
        "",
        "## Qué entendí",
        input.understood.strip() if input.understood else "",
        "",
        "## Qué no entendí",
        input.not_understood.strip() if input.not_understood else "",
        "",
        "## Siguiente paso",
        input.next_step.strip() if input.next_step else "",
        "",
    ]
    body = "\n".join(body_lines)
    content = build_note(frontmatter, body)

    filename = f"Record - Estudio {input.subject} {today}.md"

    staging_dir = settings.staging_dir or (settings.vault_root / ".mcp_staging")
    records_dir = staging_dir / "study_records"
    records_dir.mkdir(parents=True, exist_ok=True)
    cleanup_stale_records(records_dir, max_age_hours=24)

    staging_file = records_dir / filename
    staging_file.write_text(content, encoding="utf-8")

    target_vault_path = f"04 Estudios/{study_program}/{current_period}/{input.subject}/{filename}"

    if input.session_id:
        _active_sessions.pop(input.session_id, None)

    return StudyRecordDraft(
        staging_path=str(staging_file.resolve()),
        filename=filename,
        content_preview=content[:500],
        target_vault_path=target_vault_path,
        message=(
            "Review the draft and call confirm_study_record to save it to VitaOS, or discard it."
        ),
    )


async def confirm_study_record(
    input: ConfirmStudyRecordInput,
    settings: Settings,
    client: ObsidianClient,
) -> StudyRecordConfirmed:
    """Move a confirmed study record from staging into the final VitaOS vault directory."""
    staged_path = Path(input.staging_path)
    if not staged_path.exists() or not staged_path.is_file():
        raise VitaOSToolError(
            "confirm_study_record",
            f"Staged file not found: {input.staging_path}",
        )

    content = staged_path.read_text(encoding="utf-8")
    frontmatter, _ = parse_frontmatter(content)

    study = frontmatter.get("study", "Ingeniería en Sistemas Computacionales")
    period = frontmatter.get("period", "C1")
    subject = frontmatter.get("subject", "General")
    filename = staged_path.name

    target_vault_path = f"04 Estudios/{study}/{period}/{subject}/{filename}"

    await client.create_file(target_vault_path, content)
    staged_path.unlink()

    return StudyRecordConfirmed(
        final_path=target_vault_path,
        filename=filename,
        status="confirmed",
    )


async def discard_study_record(
    input: DiscardStudyRecordInput,
) -> StudyRecordDiscarded:
    """Delete a staged draft study record without writing it to the vault."""
    staged_path = Path(input.staging_path)
    if not staged_path.exists() or not staged_path.is_file():
        raise VitaOSToolError(
            "discard_study_record",
            f"Staged file not found: {input.staging_path}",
        )
    staged_path.unlink()

    return StudyRecordDiscarded(
        staging_path=str(staged_path.resolve()),
        status="discarded",
    )
