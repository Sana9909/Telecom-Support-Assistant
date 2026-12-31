from datetime import datetime
from decimal import Decimal
from typing import Literal, Protocol

from pydantic import BaseModel, Field


class Customer(BaseModel):
    """A signed-in customer. Kept on the server; never sent to a model."""

    account_id: str
    account_type: Literal["prepaid", "postpaid"]
    name: str
    phone: str = Field(repr=False)
    token: str = Field(repr=False)  # lets the telecom API check ownership itself


class Action(BaseModel):
    """One account change, from offer to outcome."""

    id: str  # also the idempotency key sent to the telecom API
    conversation_id: str
    account_id: str
    kind: Literal["buy_bundle", "cancel_subscription"]
    item: str
    price: Decimal
    status: Literal[
        "offered", "confirmed", "submitted", "completed", "failed", "unknown", "closed"
    ]
    created_at: datetime
    expires_at: datetime
    submitted_at: datetime | None = None
    reason: str | None = None
    reference: str | None = None


class Confirmation(BaseModel):
    """What the confirm and decline buttons send back. Shown once, never stored."""

    token: str
    action_id: str
    expires_at: datetime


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
    confirmation: Confirmation | None = None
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

    def add_action(self, action: Action, token_hash: str) -> None:
        """Save a new offer and close any other open one in the conversation."""
        ...

    def get_action(self, action_id: str) -> Action | None: ...

    def find_action(self, token_hash: str) -> Action | None: ...

    def open_offer(self, conversation_id: str) -> Action | None: ...

    def actions_with_status(self, account_id: str, statuses: tuple[str, ...]) -> list[Action]: ...

    def change_action(self, action: Action, expected: str) -> bool:
        """Save the action only if its stored status is still `expected`.
        Cosmos DB does the same with an ETag check."""
        ...

    def create_session(self, customer: Customer, expires: datetime) -> str: ...

    def get_session(self, token: str | None) -> Customer | None: ...

    def delete_session(self, token: str) -> None: ...
