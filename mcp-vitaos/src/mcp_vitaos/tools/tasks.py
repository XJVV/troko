from datetime import date
from typing import Any

from mcp_vitaos.models.common import ObsidianAPIError, VitaOSToolError
from mcp_vitaos.models.tasks import TaskItem, TasksResult
from mcp_vitaos.obsidian_client import ObsidianClient
from mcp_vitaos.tools.vault import _normalize_vault_path
from mcp_vitaos.utils.tasks_parser import extract_tasks_from_markdown

_TASK_FOLDERS = ["03 Projects", "04 Estudios", "01 Inbox"]


async def get_candidate_files(client: ObsidianClient) -> list[str]:
    """Find files likely to contain tasks, using search first with folder listing fallback."""
    candidate_paths: set[str] = set()

    try:
        search_results = await client.search_text("- [ ]")
        for match in search_results:
            raw_path = match.get("filename") or match.get("path")
            if not raw_path:
                continue
            try:
                path = _normalize_vault_path(str(raw_path))
            except VitaOSToolError:
                continue
            if path.endswith(".md"):
                candidate_paths.add(path)
    except ObsidianAPIError:
        pass

    if not candidate_paths:
        for folder in _TASK_FOLDERS:
            try:
                entries: list[dict[str, Any]] = await client.list_directory(folder)
                for entry in entries:
                    name = str(entry.get("name", ""))
                    raw_path = f"{folder}/{name}"
                    try:
                        safe_path = _normalize_vault_path(raw_path)
                    except VitaOSToolError:
                        continue
                    if safe_path.endswith(".md"):
                        candidate_paths.add(safe_path)
            except ObsidianAPIError:
                continue

    return sorted(candidate_paths)


async def get_tasks_today(client: ObsidianClient) -> TasksResult:
    """Retrieve all pending tasks due today or scheduled on/before today."""
    today = date.today().isoformat()
    candidate_paths = await get_candidate_files(client)

    all_tasks: list[TaskItem] = []

    for path in candidate_paths:
        try:
            content = await client.read_file(path)
            file_tasks = extract_tasks_from_markdown(content, source_file=path)
            all_tasks.extend(file_tasks)
        except ObsidianAPIError:
            continue

    filtered_tasks: list[TaskItem] = []
    for task in all_tasks:
        if task.done:
            continue

        is_due_today = task.due_date == today
        is_scheduled = task.scheduled_date is not None and task.scheduled_date <= today

        if is_due_today or is_scheduled:
            filtered_tasks.append(task)

    return TasksResult(
        date=today,
        tasks=filtered_tasks,
        total_count=len(filtered_tasks),
    )
