from pydantic import BaseModel

from mcp_vitaos.models.tasks import TaskItem


class ProjectStatusInput(BaseModel):
    project_name: str


class ProjectStatus(BaseModel):
    name: str
    path: str
    status: str
    priority: str
    life_area: str
    expected_result: str
    tasks: list[TaskItem]
    notes: str
    evidence: str
