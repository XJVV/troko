from typing import Literal

from pydantic import BaseModel, Field


class InboxCaptureInput(BaseModel):
    title: str
    body: str = ""
    context: str = ""


class InboxCaptureResult(BaseModel):
    path: str
    title: str
    captured_date: str
    status: Literal["created"] = "created"


class InboxReportInput(BaseModel):
    title: str = Field(min_length=1)
    content: str = Field(min_length=1)
    report_type: str = "report"


class InboxReportResult(BaseModel):
    path: str
    title: str
    created_date: str
    status: Literal["created"] = "created"
