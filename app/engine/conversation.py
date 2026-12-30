import logging
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timezone

from pydantic import BaseModel

from app.storage.base import Customer, Source, Store, Topic, Turn

log = logging.getLogger("app.engine")

FAILURE_REPLY = "Sorry, something went wrong and I couldn't answer. Please try again."


class Reply(BaseModel):
    text: str
    route: str | None = None
    confidence: float | None = None
    details: dict[str, str] = {}
    buttons: list[str] = []
    answer: str | None = None
    sources: list[Source] = []
    topic: Topic | None = None  # what to remember next; None keeps it unchanged


Responder = Callable[[str, Topic, Customer | None], Reply]


class ConversationNotFound(Exception):
    pass


class MessageIdReused(Exception):
    pass


class SignInRequired(Exception):
    pass


class ConversationEngine:
    def __init__(self, store: Store, responder: Responder):
        self._store = store
        self._responder = responder

    def history(self, conversation_id: str, customer: Customer | None) -> list[Turn]:
        self._check_access(conversation_id, customer)
        return self._store.list_turns(conversation_id)

    def _check_access(self, conversation_id: str, customer: Customer | None) -> None:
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
        self._check_access(conversation_id, customer)
        # Linked before any account data can be saved in it.
        if customer and self._store.claim(conversation_id, customer.account_id) != customer.account_id:
            raise ConversationNotFound
        turn = self._store.get_turn(conversation_id, message_id)
        if turn is None:
            topic = self._store.get_topic(conversation_id)
            turn = self._store.save_turn(conversation_id, *self._answer(message_id, text, topic, customer))
            self._log(conversation_id, turn)
        if turn.text != text:
            raise MessageIdReused
        return turn

    def _answer(
        self, message_id: str, text: str, topic: Topic, customer: Customer | None
    ) -> tuple[Turn, Topic | None]:
        trace_id = uuid.uuid4().hex
        created_at = datetime.now(timezone.utc).isoformat()
        started = time.perf_counter()
        try:
            reply, outcome = self._responder(text, topic, customer), "replied"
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
