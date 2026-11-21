from typing import Literal

from pydantic import BaseModel


class InboxCaptureInput(BaseModel):
    title: str
    body: str = ""
    context: str = ""


class InboxCaptureResult(BaseModel):
    path: str
    title: str
    captured_date: str
    status: Literal["created"] = "created"
