import logging
import threading
import time
import uuid
import weakref
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Literal, Protocol

from pydantic import BaseModel

from app.services.handover import BACK, HandoverService
from app.storage.base import Confirmation, Customer, Source, Store, Topic, Turn

log = logging.getLogger("app.engine")

RETURNED = "OK, you're back with me. What would you like help with?"
FAILURE_REPLY = "Sorry, something went wrong and I couldn't answer. Please try again."


class Reply(BaseModel):
    text: str
    route: str | None = None
    confidence: float | None = None
    details: dict[str, str] = {}
    buttons: list[str] = []
    answer: str | None = None
    sources: list[Source] = []
    confirmation: Confirmation | None = None
    topic: Topic | None = None  # what to remember next; None keeps it unchanged
    outcome: str = "replied"


class Responder(Protocol):
    def __call__(
        self, text: str, topic: Topic, customer: Customer | None, conversation_id: str
    ) -> Reply: ...


Choice = Literal["confirm", "decline"]
CHOICE_TEXT = {"confirm": "Confirm", "decline": "Not now"}


class ConversationNotFound(Exception):
    pass


class MessageIdReused(Exception):
    pass


class SignInRequired(Exception):
    pass


class ConversationEngine:
    def __init__(
        self, store: Store, responder: Responder, handovers: HandoverService | None = None
    ):
        self._store = store
        self._responder = responder
        self._handovers = handovers
        self._locks: weakref.WeakValueDictionary = weakref.WeakValueDictionary()
        self._locks_guard = threading.Lock()

    def history(self, conversation_id: str, customer: Customer | None) -> list[Turn]:
        self.check_access(conversation_id, customer)
        return self._store.list_turns(conversation_id)

    def check_access(self, conversation_id: str, customer: Customer | None) -> None:
        """A conversation linked to an account opens only for that account."""
        if not self._store.conversation_exists(conversation_id):
            raise ConversationNotFound
        owner = self._store.owner(conversation_id)
        if owner and customer is None:
            raise SignInRequired
        if owner and owner != customer.account_id:
            raise ConversationNotFound

    def handle(
        self, conversation_id: str, message_id: str, text: str, customer: Customer | None = None
    ) -> Turn:
        return self._take(
            conversation_id, message_id, text, customer,
            lambda topic: self._with_agent(conversation_id, message_id, text)
            or self._responder(text, topic, customer, conversation_id),
        )

    def _with_agent(self, conversation_id: str, message_id: str, text: str) -> Reply | None:
        """While a person has the chat, the assistant only passes messages on."""
        handover = self._handovers and self._handovers.live(conversation_id)
        if not handover:
            return None
        if text.casefold() == BACK.casefold():
            self._handovers.leave(handover)
            return Reply(text=RETURNED, route="handover", answer="handover_ended")
        if not self._handovers.from_customer(handover, message_id, text):
            return None  # it ended just now, so the assistant answers
        if handover.status == "active":
            return Reply(text="", route="handover", answer="with_agent", outcome="with_agent")
        return Reply(
            text=f"I've passed that on. You're number {self._handovers.position(handover)} in the queue.",
            route="handover", answer="handover_waiting", buttons=[BACK], outcome="with_agent",
        )

    def select(
        self, conversation_id: str, message_id: str, token: str, choice: Choice,
        customer: Customer | None,
    ) -> Turn:
        """A tap on a confirm or decline button."""
        return self._take(
            conversation_id, message_id, CHOICE_TEXT[choice], customer,
            lambda topic: self._responder.tap(token, choice, topic, customer, conversation_id),
        )

    def _lock(self, conversation_id: str) -> threading.Lock:
        """One message at a time per conversation, so a repeated delivery waits
        for the first. Other servers are held off by conditional writes."""
        with self._locks_guard:
            return self._locks.setdefault(conversation_id, threading.Lock())

    def _take(self, conversation_id, message_id, text, customer, respond) -> Turn:
        self.check_access(conversation_id, customer)
        # Linked before any account data can be saved in it.
        if customer and self._store.claim(conversation_id, customer.account_id) != customer.account_id:
            raise ConversationNotFound
        with self._lock(conversation_id):
            turn = self._store.get_turn(conversation_id, message_id)
            if turn is None:
                topic = self._store.get_topic(conversation_id)
                new, topic = self._answer(message_id, text, lambda: respond(topic))
                turn = self._store.save_turn(conversation_id, new, topic)
                if turn.trace_id == new.trace_id:
                    turn.confirmation = new.confirmation  # shown now, never stored
                self._log(conversation_id, turn)
        if turn.text != text:
            raise MessageIdReused
        return turn

    def _answer(
        self, message_id: str, text: str, respond: Callable[[], Reply]
    ) -> tuple[Turn, Topic | None]:
        trace_id = uuid.uuid4().hex
        created_at = datetime.now(timezone.utc).isoformat()
        started = time.perf_counter()
        try:
            reply = respond()
            outcome = reply.outcome
        except Exception as error:
            # Only the type is logged: the error text may quote the customer.
            log.error("responder_failed trace_id=%s error=%s", trace_id, type(error).__name__)
            reply, outcome = Reply(text=FAILURE_REPLY), "failed"
        turn = Turn(
            message_id=message_id,
            trace_id=trace_id,
            text=text,
            route=reply.route,
            confidence=reply.confidence,
            details=reply.details,
            reply=reply.text,
            buttons=reply.buttons,
            answer=reply.answer,
            sources=reply.sources,
            confirmation=reply.confirmation,
            outcome=outcome,
            latency_ms=round((time.perf_counter() - started) * 1000),
            created_at=created_at,
        )
        return turn, reply.topic

    def _log(self, conversation_id: str, turn: Turn) -> None:
        log.info(
            "turn trace_id=%s conversation_id=%s route=%s outcome=%s latency_ms=%d",
            turn.trace_id, conversation_id, turn.route, turn.outcome, turn.latency_ms,
        )
