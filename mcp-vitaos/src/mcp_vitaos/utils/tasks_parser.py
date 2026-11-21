import re
from pathlib import Path

from mcp_vitaos.models.tasks import TaskItem

_TASK_PATTERN = re.compile(r"^\s*-\s*\[([ xX])\]\s*(.+)$")
_DUE_PATTERN = re.compile(r"📅\s*(\d{4}-\d{2}-\d{2})")
_SCHEDULED_PATTERN = re.compile(r"🛫\s*(\d{4}-\d{2}-\d{2})")
_DONE_PATTERN = re.compile(r"✅\s*(\d{4}-\d{2}-\d{2})")
_PRIORITY_PATTERN = re.compile(r"(⏫|🔼|🔽)")


def parse_task_line(
    line: str,
    source_file: str = "",
    source_title: str = "",
) -> TaskItem | None:
    """Parse a single markdown line into a TaskItem if it matches a task pattern.

    Returns None if the line is not a task checkbox.
    """
    match = _TASK_PATTERN.match(line)
    if not match:
        return None

    marker = match.group(1)
    raw_content = match.group(2).strip()

    done = marker.lower() == "x"

    # Extract dates
    due_match = _DUE_PATTERN.search(raw_content)
    due_date = due_match.group(1) if due_match else None

    sched_match = _SCHEDULED_PATTERN.search(raw_content)
    scheduled_date = sched_match.group(1) if sched_match else None

    done_match = _DONE_PATTERN.search(raw_content)
    done_date = done_match.group(1) if done_match else None

    prio_match = _PRIORITY_PATTERN.search(raw_content)
    priority = prio_match.group(1) if prio_match else None

    # Clean description by removing emoji markers and their associated dates/parameters
    clean_desc = _DUE_PATTERN.sub("", raw_content)
    clean_desc = _SCHEDULED_PATTERN.sub("", clean_desc)
    clean_desc = _DONE_PATTERN.sub("", clean_desc)
    clean_desc = _PRIORITY_PATTERN.sub("", clean_desc)
    description = re.sub(r"\s+", " ", clean_desc).strip()

    title = source_title
    if not title and source_file:
        stem = Path(source_file).stem
        if stem.startswith("Project - "):
            title = stem[len("Project - ") :]
        elif stem.startswith("Inbox - "):
            title = stem[len("Inbox - ") :]
        else:
            title = stem

    return TaskItem(
        description=description,
        source_file=source_file,
        source_title=title,
        due_date=due_date,
        scheduled_date=scheduled_date,
        done=done,
        done_date=done_date,
        priority=priority,
    )


def extract_tasks_from_markdown(
    content: str,
    source_file: str = "",
    source_title: str = "",
) -> list[TaskItem]:
    """Extract all task items from a markdown document."""
    derived_title = source_title
    if not derived_title:
        for line in content.splitlines():
            line_str = line.strip()
            if line_str.startswith("# "):
                derived_title = line_str[2:].strip()
                break

    if not derived_title and source_file:
        stem = Path(source_file).stem
        if stem.startswith("Project - "):
            derived_title = stem[len("Project - ") :]
        elif stem.startswith("Inbox - "):
            derived_title = stem[len("Inbox - ") :]
        else:
            derived_title = stem

    tasks: list[TaskItem] = []
    for line in content.splitlines():
        task = parse_task_line(line, source_file=source_file, source_title=derived_title)
        if task:
            tasks.append(task)

    return tasks
