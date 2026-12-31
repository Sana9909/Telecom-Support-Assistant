"""The messaging channel. It turns provider events into the same engine calls
as the web chat, and engine replies into messages."""

import logging
import re
import threading
import weakref
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, StringConstraints, ValidationError, model_validator

from app.engine.conversation import ConversationEngine, ConversationNotFound, SignInRequired
from app.services.handover import HandoverService
from app.services.messaging import MessagingClient, is_genuine
from app.services.telecom import (
    SignInLocked, SignInRefused, TelecomClient, TelecomUnavailable,
)
from app.storage.base import ChannelUser, Customer, Outgoing, Store, Turn

log = logging.getLogger("app.messaging")

MAX_TEXT = 2000
CODE = re.compile(r"\d{6}")
CODE_LIFETIME = timedelta(minutes=5)

CODE_SENT = ("If this number has an account, we've sent it a 6-digit code by text message. "
             "Reply with the code to continue.")
CODE_FAILED = "I can't check your number right now. Please try again in a few minutes."
CODE_WRONG = "That code didn't work. Check it, or ask your question again for a new one."
CODE_LOCKED = "Too many attempts. Please try again in 15 minutes."
CODE_ACCEPTED = "Thanks, you're signed in. Please choose again."
OLD_BUTTON = "That button is out of date. Nothing was changed."
TEXT_ONLY = "I can only read text messages. Please type your question."
TOO_LONG = "That message is too long. Please send a shorter one."

Id = Annotated[str, StringConstraints(min_length=1, max_length=100)]


class Event(BaseModel):
    event_id: Id
    sender: Annotated[str, StringConstraints(pattern=r"^\+?\d{5,15}$")]
    type: str
    text: str | None = None
    payload: Annotated[str, StringConstraints(max_length=2300)] | None = None

    @model_validator(mode="before")
    @classmethod
    def _from(cls, data):
        return {**data, "sender": data.get("from")} if isinstance(data, dict) else data


class Accepted(BaseModel):
    status: Literal["ok"] = "ok"


class MessagingChannel:
    def __init__(
        self, engine: ConversationEngine, store: Store, telecom: TelecomClient,
        handovers: HandoverService, client: MessagingClient, session_minutes: int,
    ):
        self._engine, self._store, self._telecom = engine, store, telecom
        self._handovers, self._client = handovers, client
        self._session = timedelta(minutes=session_minutes)
        self._locks: weakref.WeakValueDictionary = weakref.WeakValueDictionary()
        self._guard = threading.Lock()

    def _lock(self, key: str) -> threading.RLock:
        with self._guard:
            return self._locks.setdefault(key, threading.RLock())

    def receive(self, event: Event) -> bool:
        """Handle an event once, then deliver. False asks the provider to repeat
        the event, which resends the reply without handling it again."""
        with self._lock(event.sender):
            user = self._store.channel_user(event.sender)
            buttons: list[dict[str, str]] = []
            if not self._store.event_seen(event.event_id):
                buttons = self._handle(event, user)
                self._store.mark_event(event.event_id)
            return self._deliver(user.conversation_id, event.event_id, buttons)

    def push(self, conversation_id: str) -> bool:
        """Send what the desk has said, if this chat is on this channel."""
        user = self._store.channel_user_in(conversation_id)
        return self._deliver(conversation_id) if user else True

    # Understanding an event

    def _handle(self, event: Event, user: ChannelUser) -> list[dict[str, str]]:
        customer = self._store.get_session(user.session_token)
        text = (event.text or "").strip()
        if event.type == "button" and event.payload:
            kind, _, rest = event.payload.partition(":")
            if kind in ("confirm", "decline") and 0 < len(rest) <= 200:
                return self._ask(event, user, "", lambda: self._engine.select(
                    user.conversation_id, event.event_id, rest, kind, customer))
            shown_with, _, text = rest.partition(":")
            if kind != "say" or not text:
                return self._say(user, event, OLD_BUTTON)
            if text in ("Yes", "No") and shown_with != self._last_message(user):
                # It would answer whichever question is open now.
                return self._say(user, event, OLD_BUTTON)
        elif event.type != "text" or not text:
            return self._say(user, event, TEXT_ONLY)
        if len(text) > MAX_TEXT:
            return self._say(user, event, TOO_LONG)

        waiting = user.code_expires_at and user.code_expires_at > _now()
        if waiting and CODE.fullmatch(text):  # a code never reaches the engine or its records
            if customer is None:
                problem, customer = self._sign_in(user, text)
                if problem:
                    return self._say(user, event, problem)
            text, user.question, user.code_expires_at = user.question, None, None
            self._store.save_channel_user(user)
            if not text:
                return self._say(user, event, CODE_ACCEPTED)
        return self._ask(event, user, text, lambda: self._engine.handle(
            user.conversation_id, event.event_id, text, customer))

    def _ask(self, event: Event, user: ChannelUser, question: str, ask) -> list[dict[str, str]]:
        try:
            turn = ask()
        except SignInRequired:
            return self._say(user, event, self._send_code(user, question))
        except ConversationNotFound:
            log.error("messaging_wrong_account event_id=%s", event.event_id)
            return self._say(user, event, CODE_FAILED)
        reply = turn.reply
        if turn.answer == "needs_sign_in":
            reply = f"{reply}\n\n{self._send_code(user, question)}"
        if not reply:  # a person has the chat
            return []
        self._store.add_outgoing(Outgoing(
            key=event.event_id, conversation_id=user.conversation_id, text=reply,
            buttons=[_say_button(turn, label) for label in turn.buttons],
        ))
        if turn.confirmation is None:
            return []
        # Kept out of the outbox, because it holds the token. If this delivery
        # fails, the customer can still reply yes or no.
        return [
            {"label": label, "payload": f"{choice}:{turn.confirmation.token}"}
            for choice, label in (("confirm", "Confirm"), ("decline", "Not now"))
        ]

    def _last_message(self, user: ChannelUser) -> str | None:
        turns = self._store.list_turns(user.conversation_id)
        return turns[-1].message_id if turns else None

    # Signing in with a code sent to the sender's own number

    def _send_code(self, user: ChannelUser, question: str) -> str:
        try:
            self._telecom.send_code(user.sender)
        except SignInLocked:
            return CODE_LOCKED
        except TelecomUnavailable:
            return CODE_FAILED
        user.question, user.code_expires_at = question, _now() + CODE_LIFETIME
        self._store.save_channel_user(user)
        return CODE_SENT

    def _sign_in(self, user: ChannelUser, code: str) -> tuple[str | None, Customer | None]:
        try:
            customer = self._telecom.sign_in_with_code(user.sender, code)
        except SignInRefused:
            return CODE_WRONG, None
        except SignInLocked:
            return CODE_LOCKED, None
        except TelecomUnavailable:
            return CODE_FAILED, None
        user.session_token = self._store.create_session(customer, _now() + self._session)
        self._store.save_channel_user(user)
        return None, customer

    # Sending

    def _say(self, user: ChannelUser, event: Event, text: str) -> list[dict[str, str]]:
        self._store.add_outgoing(Outgoing(
            key=event.event_id, conversation_id=user.conversation_id, text=text))
        return []

    def _deliver(self, conversation_id: str, key: str = "", buttons: list[dict[str, str]] = []) -> bool:
        """Send everything not yet delivered, in order. Stops at the first failure."""
        with self._lock("out:" + conversation_id):
            user = self._store.channel_user_in(conversation_id)
            for message in self._handovers.updates(conversation_id):
                said = message.text if message.author == "system" else f"{message.author}: {message.text}"
                self._store.add_outgoing(Outgoing(
                    key=f"desk-{message.seq}", conversation_id=conversation_id, text=said))
            for message in self._store.undelivered(conversation_id):
                extra = buttons if message.key == key else []
                if not self._client.send(
                    message.key, user.sender, message.text, [*extra, *message.buttons]
                ):
                    return False
                self._store.mark_delivered(message.key)
            return True


def _say_button(turn: Turn, label: str) -> dict[str, str]:
    return {"label": label, "payload": f"say:{turn.message_id}:{label}"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def build_messaging_router(channel: MessagingChannel, secret: str | None) -> APIRouter:
    router = APIRouter(prefix="/v1/channels/messaging")

    async def genuine_event(
        request: Request, x_timestamp: Annotated[str, Header()] = "",
        x_signature: Annotated[str, Header()] = "",
    ) -> Event:
        body = await request.body()
        if not is_genuine(secret, x_timestamp, x_signature, body):
            raise HTTPException(403, "Not a genuine event")
        try:
            return Event.model_validate_json(body)
        except ValidationError:
            raise HTTPException(422, "Event not understood") from None

    @router.post("/webhook")
    def webhook(event: Annotated[Event, Depends(genuine_event)]) -> Accepted:
        if not channel.receive(event):
            raise HTTPException(503, "Reply not delivered. Send this event again.")
        return Accepted()

    return router
