from datetime import date
from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, StringConstraints

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Document(BaseModel):
    """One whole FAQ, plan, policy or procedure. It is never split, so steps
    stay with their conditions."""

    id: Text
    version: int
    title: Text
    kind: Literal["plan", "faq", "policy", "guide"]
    topic: Text  # documents sharing a topic answer the same question
    account_type: Literal["any", "prepaid", "postpaid"]
    device: Literal["any", "iphone", "android"]
    status: Literal["approved", "draft"]
    effective_from: date
    effective_to: date | None = None  # last day in force
    link: Annotated[str, StringConstraints(pattern=r"^https://\S+$")]
    keywords: str = ""
    body: Text

    def in_force(self, day: date) -> bool:
        return self.effective_from <= day and (not self.effective_to or day <= self.effective_to)


class Skipped(BaseModel):
    file: str
    reason: str


class Release(BaseModel):
    release_id: str
    created_at: str
    approver: str
    documents: list[Document]
    skipped: list[Skipped]


class ReleaseNotFound(Exception):
    pass


class NoActiveRelease(Exception):
    pass


class ReleaseStore(Protocol):
    """Immutable releases plus one pointer to the active one, like an Azure AI
    Search index alias."""

    def save(self, release: Release) -> None: ...

    def activate(self, release_id: str) -> None: ...

    def active_id(self) -> str | None: ...

    def get(self, release_id: str) -> Release: ...

    def list_ids(self) -> list[str]: ...
