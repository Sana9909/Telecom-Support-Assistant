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


class HandoverSummary(BaseModel):
    """What an agent is told. The customer is shown the same before agreeing."""

    issue: str
    journey: str | None = None
    steps_given: list[str] = []
    requests: list[str] = []
    trace_id: str


class Handover(BaseModel):
    """A chat passed to a person, or a request to be called back."""

    id: str
    conversation_id: str
    kind: Literal["chat", "callback"]
    status: Literal["offered", "waiting", "active", "requested", "ended", "closed"]
    account_id: str | None = None
    name: str | None = None
    phone: str | None = Field(default=None, repr=False)  # only for a callback
    summary: HandoverSummary
    agent: str | None = None
    created_at: datetime
    expires_at: datetime
    queued_at: datetime | None = None


class DeskMessage(BaseModel):
    seq: int
    handover_id: str
    author: str  # "customer", "system" or the agent's name
    text: str
    created_at: datetime


class ChannelUser(BaseModel):
    """A messaging customer's chat and sign-in."""

    sender: str = Field(repr=False)
    conversation_id: str
    session_token: str | None = Field(default=None, repr=False)
    question: str | None = None  # asked again once they are signed in
    code_expires_at: datetime | None = None


class Outgoing(BaseModel):
    """A message to deliver on the messaging channel."""

    key: str
    conversation_id: str
    text: str
    buttons: list[dict[str, str]] = []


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
    outcome: str  # "replied", "failed" or "with_agent"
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

    def actions_in(self, conversation_id: str) -> list[Action]: ...

    def add_handover(self, handover: Handover) -> None: ...

    def get_handover(self, handover_id: str) -> Handover | None: ...

    def handover_in(self, conversation_id: str, statuses: tuple[str, ...]) -> Handover | None: ...

    def handovers_with(self, statuses: tuple[str, ...]) -> list[Handover]:
        """Oldest in the queue first."""
        ...

    def change_handover(self, handover: Handover, expected: str) -> bool:
        """Save only if the stored status is still `expected`."""
        ...

    def add_desk_message(
        self, handover_id: str, key: str, author: str, text: str, at: datetime
    ) -> bool:
        """Save once per key, only while the handover is waiting or active.
        Returns whether the message is saved."""
        ...

    def desk_messages(self, conversation_id: str, after: int = 0) -> list[DeskMessage]: ...

    def desk_seen(self) -> datetime | None: ...

    def set_desk_seen(self, at: datetime) -> None: ...

    def channel_user(self, sender: str) -> ChannelUser:
        """The sender's record, with a new conversation the first time."""
        ...

    def channel_user_in(self, conversation_id: str) -> ChannelUser | None: ...

    def save_channel_user(self, user: ChannelUser) -> None: ...

    def event_seen(self, event_id: str) -> bool: ...

    def mark_event(self, event_id: str) -> None: ...

    def add_outgoing(self, message: Outgoing) -> None:
        """Queue a message once per key."""
        ...

    def undelivered(self, conversation_id: str) -> list[Outgoing]: ...

    def mark_delivered(self, key: str) -> None: ...

    def create_session(self, customer: Customer, expires: datetime) -> str: ...

    def get_session(self, token: str | None) -> Customer | None: ...

    def delete_session(self, token: str) -> None: ...
