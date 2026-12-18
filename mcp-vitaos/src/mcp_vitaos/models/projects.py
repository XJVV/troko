from typing import Literal

from pydantic import BaseModel

from mcp_vitaos.models.tasks import TaskItem


class ProjectStatusInput(BaseModel):
    project_name: str


class ProjectStatus(BaseModel):
    found: Literal[True] = True
    name: str
    path: str
    status: str
    priority: str
    life_area: str
    expected_result: str
    tasks: list[TaskItem]
    notes: str
    evidence: str


class ProjectNotFound(BaseModel):
    found: Literal[False] = False
    project_name: str
    message: str


class ProjectSummary(BaseModel):
    name: str
    path: str
    kind: Literal["note", "folder"]
    status: str = ""
    priority: str = ""
    life_area: str = ""
    pending_tasks: int = 0


class ProjectListResult(BaseModel):
    count: int
    projects: list[ProjectSummary]
