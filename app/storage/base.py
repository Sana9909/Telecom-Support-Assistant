from datetime import datetime
from typing import Literal, Protocol

from pydantic import BaseModel, Field


class Customer(BaseModel):
    """A signed-in customer. Kept on the server; never sent to a model."""

    account_id: str
    account_type: Literal["prepaid", "postpaid"]
    name: str
    phone: str = Field(repr=False)
    token: str = Field(repr=False)  # lets the telecom API check ownership itself


class Source(BaseModel):
    id: str
    version: int
    title: str
    link: str


class Option(BaseModel):
    """A choice shown to the customer and what picking it means."""

    label: str
    journey: str
    query: str | None = None


class Focus(BaseModel):
    journey: str | None = None
    query: str | None = None  # the last question that makes sense on its own
    source_topic: str | None = None  # the knowledge topic last answered from
    details: dict[str, str] = {}


class Topic(Focus):
    """What the assistant remembers between messages."""

    device: str | None = None
    options: list[Option] = []
    paused: Focus | None = None


class Turn(BaseModel):
    message_id: str
    trace_id: str
    text: str
    route: str | None
    confidence: float | None = None
    details: dict[str, str] = {}
    reply: str
    buttons: list[str]
    answer: str | None = None  # how a knowledge answer ended, such as "conflict"
    sources: list[Source] = []
    outcome: str  # "replied" or "failed"
    latency_ms: int
    created_at: str


class Store(Protocol):
    """What the engine needs from storage. Cosmos DB can implement this later."""

    def create_conversation(self) -> str: ...

    def conversation_exists(self, conversation_id: str) -> bool: ...

    def get_turn(self, conversation_id: str, message_id: str) -> Turn | None: ...

    def get_topic(self, conversation_id: str) -> Topic: ...

    def save_turn(self, conversation_id: str, turn: Turn, topic: Topic | None = None) -> Turn:
        """Save once per message ID, with the topic it leads to. Returns the
        stored turn, which is the earlier one if this message was already saved."""
        ...

    def list_turns(self, conversation_id: str) -> list[Turn]: ...

    def owner(self, conversation_id: str) -> str | None: ...

    def claim(self, conversation_id: str, account_id: str) -> str:
        """Link a conversation to an account once. Returns the account it is
        linked to, which may be an earlier one."""
        ...

    def create_session(self, customer: Customer, expires: datetime) -> str: ...

    def get_session(self, token: str | None) -> Customer | None: ...

    def delete_session(self, token: str) -> None: ...
