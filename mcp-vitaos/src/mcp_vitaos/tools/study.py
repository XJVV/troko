import stat
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from mcp_vitaos.config import Settings, get_settings
from mcp_vitaos.models.common import ObsidianAPIError
from mcp_vitaos.models.study import (
    ConfirmStudyRecordInput,
    DiscardStudyRecordInput,
    StudyRecordConfirmed,
    StudyRecordDiscarded,
    StudyRecordDraft,
    StudyRecordInput,
    StudyRecordsListInput,
    StudyRecordsListResult,
    StudyRecordSummary,
    StudySessionInput,
    StudySessionResult,
)
from mcp_vitaos.obsidian_client import ObsidianClient
from mcp_vitaos.utils.frontmatter import build_note, parse_frontmatter

_active_sessions: dict[str, StudySessionResult] = {}

_RESERVED_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)


def _validate_path_segment(value: Any, field_name: str) -> str:
    """Validate a single path component (study, period, subject, or filename)."""
    if not isinstance(value, str):
        raise ValueError(f"Invalid {field_name}: expected a non-empty string.")

    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"Invalid {field_name}: must not be empty.")
    if len(cleaned) > 200:
        raise ValueError(f"Invalid {field_name}: exceeds maximum length.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError(f"Invalid {field_name}: contains control characters.")
    if "/" in cleaned or "\\" in cleaned:
        raise ValueError(f"Invalid {field_name}: path separators are not allowed.")
    if ".." in cleaned or cleaned.startswith("."):
        raise ValueError(f"Invalid {field_name}: traversal or dot-prefixed names are not allowed.")

    stem = cleaned.split(".", 1)[0].casefold()
    if stem in _RESERVED_NAMES:
        raise ValueError(f"Invalid {field_name}: reserved name {cleaned!r} is not allowed.")

    return cleaned


def _authorized_records_dir(settings: Settings) -> Path:
    """Return the authorized ``.mcp_staging/study_records`` directory, checking for symlinks."""
    staging_dir = (
        settings.staging_dir
        if settings.staging_dir is not None
        else (settings.vault_root / ".mcp_staging")
    )
    if staging_dir.is_symlink():
        raise ValueError("Authorized staging directory must not be a symlink.")
    records_dir = staging_dir / "study_records"
    if records_dir.is_symlink():
        raise ValueError("Authorized study_records staging directory must not be a symlink.")
    return records_dir


def _check_no_symlinks_under(
    base: Path, candidate: Path, *, label: str = "staging directory"
) -> None:
    """Ensure every component from *base* down to *candidate* is not a symlink."""
    rel = candidate.relative_to(base)
    cursor = base
    for part in rel.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError(f"Symlinks are not allowed inside the {label}.")


def _validate_staging_path(raw_path: str, settings: Settings) -> Path:
    """Strictly validate *raw_path* as an existing regular file inside ``study_records``."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("Invalid staging_path: path must not be empty.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_path):
        raise ValueError("Invalid staging_path: contains control characters.")

    records_dir = _authorized_records_dir(settings)
    records_resolved = records_dir.resolve()

    candidate = Path(raw_path)
    if ".." in candidate.parts:
        raise ValueError("Invalid staging_path: path traversal ('..') is not allowed.")
    if not candidate.is_absolute():
        candidate = records_dir / candidate

    if candidate.is_symlink():
        raise ValueError("Invalid staging_path: symlinks are not allowed.")

    if candidate.is_relative_to(records_dir):
        _check_no_symlinks_under(records_dir, candidate)
    elif candidate.is_relative_to(records_resolved):
        _check_no_symlinks_under(records_resolved, candidate)
    else:
        raise ValueError(
            "Invalid staging_path: path is outside the authorized study_records staging directory."
        )

    resolved = candidate.resolve()
    if resolved == records_resolved or not resolved.is_relative_to(records_resolved):
        raise ValueError(
            "Invalid staging_path: path must point to a file strictly inside study_records."
        )

    try:
        st = resolved.lstat()
    except FileNotFoundError as exc:
        raise ValueError(f"Invalid staging_path: staged file not found: {raw_path}") from exc
    except OSError as exc:
        raise ValueError(f"Invalid staging_path: cannot inspect file: {exc}") from exc

    if stat.S_ISLNK(st.st_mode):
        raise ValueError("Invalid staging_path: symlinks are not allowed.")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("Invalid staging_path: target must be a regular file.")
    if resolved.suffix.lower() != ".md":
        raise ValueError("Invalid staging_path: only Markdown (.md) study records are allowed.")

    return resolved


def _build_validated_vault_target(
    settings: Settings,
    *,
    study: Any,
    period: Any,
    subject: Any,
    filename: Any,
) -> str:
    """Validate segments and ensure final destination stays inside ``vault_root``."""
    clean_study = _validate_path_segment(study, "study")
    clean_period = _validate_path_segment(period, "period")
    clean_subject = _validate_path_segment(subject, "subject")
    clean_filename = _validate_path_segment(filename, "filename")

    rel_target = Path("04 Estudios") / clean_study / clean_period / clean_subject / clean_filename
    vault_root = settings.vault_root
    vault_resolved = vault_root.resolve()
    dest_path = vault_root / rel_target

    if dest_path.is_symlink():
        raise ValueError("Invalid destination path: symlinks are not allowed.")
    _check_no_symlinks_under(vault_root, dest_path, label="vault destination")

    dest_resolved = dest_path.resolve()
    if dest_resolved == vault_resolved or not dest_resolved.is_relative_to(vault_resolved):
        raise ValueError("Invalid destination path: escapes vault_root.")

    return rel_target.as_posix()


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
    if not records_dir.exists() or records_dir.is_symlink():
        return []
    now = datetime.now().timestamp()
    max_age_seconds = max_age_hours * 3600
    cleaned: list[str] = []
    for file_path in records_dir.glob("*.md"):
        if not file_path.is_symlink() and file_path.is_file():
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
    clean_subject = _validate_path_segment(input.subject, "subject")
    current_period = _validate_path_segment(await get_current_period(client), "period")
    study_program = _validate_path_segment(settings.study_program, "study")
    today = date.today().isoformat()

    frontmatter = {
        "type": "study-record",
        "date": today,
        "study": study_program,
        "period": current_period,
        "subject": clean_subject,
        "hours": input.hours,
        "difficulty": input.difficulty,
        "performance": input.performance,
        "life_area": "Educación",
    }

    body_lines = [
        f"# Record — Estudio {clean_subject} — {today}",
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

    base_filename = _validate_path_segment(
        f"Record - Estudio {clean_subject} {today}.md", "filename"
    )

    records_dir = _authorized_records_dir(settings)
    records_dir.mkdir(parents=True, exist_ok=True)
    cleanup_stale_records(records_dir, max_age_hours=24)

    # Never overwrite another unconfirmed draft for the same subject and date.
    filename = base_filename
    while True:
        staging_file = records_dir / filename
        try:
            with staging_file.open("x", encoding="utf-8") as handle:
                handle.write(content)
            break
        except FileExistsError:
            suffix = uuid4().hex[:8]
            filename = _validate_path_segment(
                f"Record - Estudio {clean_subject} {today} {suffix}.md", "filename"
            )

    target_vault_path = _build_validated_vault_target(
        settings,
        study=study_program,
        period=current_period,
        subject=clean_subject,
        filename=filename,
    )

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
    staged_path = _validate_staging_path(input.staging_path, settings)

    content = staged_path.read_text(encoding="utf-8")
    frontmatter, _ = parse_frontmatter(content)

    if not isinstance(frontmatter, dict):
        raise ValueError("Invalid study record: frontmatter must be a mapping.")
    if frontmatter.get("type") != "study-record":
        raise ValueError("Invalid study record: frontmatter type must be 'study-record'.")

    required_fields = ("study", "period", "subject")
    missing_fields = [field for field in required_fields if field not in frontmatter]
    if missing_fields:
        missing = ", ".join(missing_fields)
        raise ValueError(f"Invalid study record: missing required frontmatter field(s): {missing}.")

    study = frontmatter["study"]
    period = frontmatter["period"]
    subject = frontmatter["subject"]
    filename = staged_path.name

    target_vault_path = _build_validated_vault_target(
        settings,
        study=study,
        period=period,
        subject=subject,
        filename=filename,
    )

    await client.create_file(target_vault_path, content)
    staged_path.unlink()

    return StudyRecordConfirmed(
        final_path=target_vault_path,
        filename=filename,
        status="confirmed",
    )


async def discard_study_record(
    input: DiscardStudyRecordInput,
    settings: Settings | None = None,
) -> StudyRecordDiscarded:
    """Delete a staged draft study record without writing it to the vault."""
    resolved_settings = settings if settings is not None else get_settings()
    staged_path = _validate_staging_path(input.staging_path, resolved_settings)
    staged_path.unlink()

    return StudyRecordDiscarded(
        staging_path=str(staged_path),
        status="discarded",
    )


def _fold_text(value: str) -> str:
    norm = unicodedata.normalize("NFKD", value)
    return "".join(c for c in norm if not unicodedata.combining(c)).casefold().strip()


async def list_study_records(
    input: StudyRecordsListInput,
    client: ObsidianClient,
) -> StudyRecordsListResult:
    """List study records in 04 Estudios/ with optional subject, period, or study filters."""
    record_paths: list[str] = []

    async def _walk(folder: str, depth: int) -> None:
        if depth > 5:
            return
        try:
            items = await client.list_directory(folder)
        except ObsidianAPIError:
            return
        for item in sorted(items, key=lambda e: str(e.get("name", "")).casefold()):
            name = str(item.get("name", "")).strip("/")
            if not name or name.startswith("."):
                continue
            rel = f"{folder}/{name}"
            if item.get("type") == "folder":
                await _walk(rel, depth + 1)
            elif name.endswith(".md") and name.startswith("Record -"):
                record_paths.append(rel)

    await _walk("04 Estudios", 1)

    wanted_subject = _fold_text(input.subject) if input.subject else ""
    wanted_period = _fold_text(input.period) if input.period else ""
    wanted_study = _fold_text(input.study) if input.study else ""

    matched: list[StudyRecordSummary] = []
    for path in record_paths:
        try:
            raw = await client.read_file(path)
        except ObsidianAPIError:
            continue
        fm, _ = parse_frontmatter(raw)
        if not isinstance(fm, dict) or fm.get("type") not in (None, "study-record"):
            if fm.get("type") != "study-record":
                continue
        study_val = str(fm.get("study", ""))
        period_val = str(fm.get("period", ""))
        subject_val = str(fm.get("subject", ""))
        if wanted_subject and wanted_subject not in _fold_text(subject_val):
            continue
        if wanted_period and wanted_period != _fold_text(period_val):
            continue
        if wanted_study and wanted_study not in _fold_text(study_val):
            continue
        try:
            hours_val = float(fm.get("hours", 0.0) or 0.0)
        except (TypeError, ValueError):
            hours_val = 0.0
        try:
            diff_val = int(fm["difficulty"]) if fm.get("difficulty") is not None else None
        except (TypeError, ValueError):
            diff_val = None
        try:
            perf_val = int(fm["performance"]) if fm.get("performance") is not None else None
        except (TypeError, ValueError):
            perf_val = None
        matched.append(
            StudyRecordSummary(
                path=path,
                date=str(fm.get("date", "")),
                study=study_val,
                period=period_val,
                subject=subject_val,
                hours=hours_val,
                difficulty=diff_val,
                performance=perf_val,
            )
        )

    matched.sort(key=lambda r: (r.date, r.path), reverse=True)
    limited = matched[: input.limit]
    total_hours = round(sum(r.hours for r in matched), 2)
    diffs = [r.difficulty for r in matched if r.difficulty is not None]
    perfs = [r.performance for r in matched if r.performance is not None]
    avg_diff = round(sum(diffs) / len(diffs), 2) if diffs else None
    avg_perf = round(sum(perfs) / len(perfs), 2) if perfs else None

    return StudyRecordsListResult(
        count=len(matched),
        total_hours=total_hours,
        avg_difficulty=avg_diff,
        avg_performance=avg_perf,
        active_sessions=list(_active_sessions.values()),
        records=limited,
    )
