import re
from datetime import date
from uuid import uuid4

from mcp_vitaos.models.common import ObsidianAPIError
from mcp_vitaos.models.inbox import (
    InboxCaptureInput,
    InboxCaptureResult,
    InboxReportInput,
    InboxReportResult,
)
from mcp_vitaos.obsidian_client import ObsidianClient
from mcp_vitaos.utils.frontmatter import build_note


def sanitize_filename(title: str) -> str:
    """Remove filesystem-illegal characters from title."""
    cleaned = re.sub(r'[\\/*?:"<>|¿?¡!]', "", title)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned if cleaned else "Untitled"


async def capture_inbox(
    input: InboxCaptureInput,
    client: ObsidianClient,
) -> InboxCaptureResult:
    """Capture a new idea or thought to 01 Inbox/ with raw status."""
    today = date.today().isoformat()

    frontmatter = {
        "type": "inbox",
        "status": "raw",
        "captured": today,
    }

    body_lines = [
        f"# {input.title}",
        "## Entrada",
        input.body.strip() if input.body else "",
        "## Contexto",
        input.context.strip() if input.context else "",
        "## Procesamiento",
        "",
    ]
    body = "\n".join(body_lines)

    content = build_note(frontmatter, body)
    safe_title = sanitize_filename(input.title)
    filename = f"Inbox - {safe_title}.md"
    vault_path = f"01 Inbox/{filename}"

    await client.create_file(vault_path, content)

    return InboxCaptureResult(
        path=vault_path,
        title=input.title,
        captured_date=today,
        status="created",
    )


async def create_inbox_report(
    input: InboxReportInput,
    client: ObsidianClient,
) -> InboxReportResult:
    """Create a structured Markdown report note inside 01 Inbox/ without overwriting."""
    today = date.today().isoformat()
    frontmatter = {
        "type": input.report_type.strip() or "report",
        "status": "raw",
        "captured": today,
    }
    body = input.content.strip()
    if not body.startswith("# "):
        body = f"# {input.title.strip()}\n\n{body}"
    note_content = build_note(frontmatter, body + "\n")

    safe_title = sanitize_filename(input.title)
    candidate_paths = [
        f"01 Inbox/Inbox - {safe_title}.md",
        f"01 Inbox/Inbox - {safe_title} {today}.md",
        *(f"01 Inbox/Inbox - {safe_title} {today} {uuid4().hex[:6]}.md" for _ in range(3)),
    ]
    last_exc: ObsidianAPIError | None = None
    for vault_path in candidate_paths:
        try:
            await client.create_file(vault_path, note_content)
            return InboxReportResult(
                path=vault_path,
                title=input.title.strip(),
                created_date=today,
                status="created",
            )
        except ObsidianAPIError as exc:
            if exc.status_code != 409:
                raise
            last_exc = exc
    assert last_exc is not None
    raise last_exc
