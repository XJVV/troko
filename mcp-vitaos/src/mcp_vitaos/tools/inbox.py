import re
from datetime import date

from mcp_vitaos.models.inbox import InboxCaptureInput, InboxCaptureResult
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
