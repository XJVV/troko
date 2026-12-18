from mcp_vitaos.models.common import ObsidianAPIError
from mcp_vitaos.models.projects import (
    ProjectListResult,
    ProjectNotFound,
    ProjectStatus,
    ProjectStatusInput,
    ProjectSummary,
)
from mcp_vitaos.obsidian_client import ObsidianClient
from mcp_vitaos.utils.frontmatter import parse_frontmatter
from mcp_vitaos.utils.tasks_parser import extract_tasks_from_markdown


def extract_sections(body: str) -> dict[str, str]:
    """Extract content under ## headings into a dictionary."""
    sections: dict[str, list[str]] = {}
    current_section: str | None = None

    for line in body.splitlines():
        if line.startswith("## "):
            current_section = line[3:].strip()
            sections[current_section] = []
        elif line.startswith("# ") and not line.startswith("## "):
            current_section = None
        elif current_section is not None:
            sections[current_section].append(line)

    return {k: "\n".join(v).strip() for k, v in sections.items()}


def _build_project_status(clean_name: str, vault_path: str, content: str) -> ProjectStatus:
    frontmatter, body = parse_frontmatter(content)
    sections = extract_sections(body)

    proximas_acciones = sections.get("Próximas acciones", "")
    tasks = extract_tasks_from_markdown(
        proximas_acciones,
        source_file=vault_path,
        source_title=clean_name,
    )

    return ProjectStatus(
        name=clean_name,
        path=vault_path,
        status=str(frontmatter.get("status", "")),
        priority=str(frontmatter.get("priority", "")),
        life_area=str(frontmatter.get("life_area", "")),
        expected_result=sections.get("Resultado esperado", ""),
        tasks=tasks,
        notes=sections.get("Notas", ""),
        evidence=sections.get("Evidencia", ""),
    )


async def get_project_status(
    input: ProjectStatusInput,
    client: ObsidianClient,
) -> ProjectStatus | ProjectNotFound:
    """Fetch status, metadata and tasks for a specific VitaOS project."""
    name = input.project_name.strip()
    clean_name = name
    if clean_name.endswith(".md"):
        clean_name = clean_name[:-3]
    if clean_name.startswith("Project - "):
        clean_name = clean_name[len("Project - ") :]

    filename = f"Project - {clean_name}.md"
    vault_path = f"03 Projects/{filename}"

    try:
        content = await client.read_file(vault_path)
    except ObsidianAPIError as exc:
        # ObsidianClient already turns httpx 404s into ObsidianAPIError.
        if exc.status_code == 404:
            return ProjectNotFound(
                project_name=clean_name,
                message="El proyecto no existe en la carpeta 03 Projects/",
            )
        raise
    return _build_project_status(clean_name, vault_path, content)


async def list_projects(client: ObsidianClient) -> ProjectListResult:
    """List projects and project folders under 03 Projects/."""
    items = await client.list_directory("03 Projects")
    projects: list[ProjectSummary] = []
    for item in sorted(items, key=lambda e: str(e.get("name", "")).casefold()):
        name = str(item.get("name", "")).strip("/")
        if not name or name.startswith("."):
            continue
        rel = f"03 Projects/{name}"
        if item.get("type") == "folder":
            projects.append(ProjectSummary(name=name, path=rel, kind="folder"))
            continue
        if not name.endswith(".md"):
            continue
        display_name = name[:-3]
        if display_name.startswith("Project - "):
            display_name = display_name[len("Project - ") :]
        try:
            raw = await client.read_file(rel)
            status = _build_project_status(display_name, rel, raw)
            projects.append(
                ProjectSummary(
                    name=display_name,
                    path=rel,
                    kind="note",
                    status=status.status,
                    priority=status.priority,
                    life_area=status.life_area,
                    pending_tasks=sum(1 for t in status.tasks if not t.done),
                )
            )
        except ObsidianAPIError:
            projects.append(ProjectSummary(name=display_name, path=rel, kind="note"))
    return ProjectListResult(count=len(projects), projects=projects)
