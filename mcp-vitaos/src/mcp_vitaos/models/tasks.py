from pydantic import BaseModel


class TaskItem(BaseModel):
    description: str
    source_file: str
    source_title: str
    due_date: str | None = None
    scheduled_date: str | None = None
    done: bool = False
    done_date: str | None = None
    priority: str | None = None


class TasksResult(BaseModel):
    date: str
    tasks: list[TaskItem]
    total_count: int
