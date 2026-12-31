"""Passing a chat to a person, always with the customer's consent.

    chat:     offered -> waiting -> active -> ended
    callback: offered -> requested -> ended
    either:   offered -> closed

The queue and agent desk are kept here. A real contact centre can replace them.
"""

import uuid
from collections.abc import Callable
from datetime import datetime, timedelta

from app.storage.base import Customer, DeskMessage, Handover, HandoverSummary, Store

# These must match the published support hours document.
OPENS, CLOSES, OPEN_DAYS = 8, 20, {0, 1, 2, 3, 4, 5}
MAX_WAITING = 5
OFFER_LIFETIME = timedelta(minutes=5)
# Browsers slow a hidden page to one check a minute, so allow for that.
DESK_QUIET = timedelta(seconds=90)
LIVE = ("waiting", "active")

BACK = "Back to the assistant"
ENDED = "The chat with our support team has ended. I'm back to help."


class HandoverNotFound(Exception):
    pass


class WrongStatus(Exception):
    pass


class HandoverService:
    def __init__(self, store: Store, now: Callable[[], datetime] | None = None):
        self._store = store
        self._now = now or (lambda: datetime.now().astimezone())
        # Channels that push messages set this. Returns False if delivery failed.
        self.notify: Callable[[str], bool] = lambda conversation_id: True

    # Hours and queue

    def is_open(self) -> bool:
        now = self._now()
        return now.weekday() in OPEN_DAYS and OPENS <= now.hour < CLOSES

    def has_room(self) -> bool:
        seen = self._store.desk_seen()
        return (
            seen is not None and self._now() - seen <= DESK_QUIET
            and len(self._store.handovers_with(("waiting",))) < MAX_WAITING
        )

    def next_opening(self) -> str:
        now = self._now()
        days = 0 if now.hour < OPENS else 1
        while (now.weekday() + days) % 7 not in OPEN_DAYS:
            days += 1
        day = {0: "today", 1: "tomorrow"}.get(days) or f"{now + timedelta(days=days):%A}"
        return f"{day} at {OPENS}:00"

    # The customer's side

    def offer(
        self, conversation_id: str, customer: Customer | None, summary: HandoverSummary, kind: str
    ) -> Handover:
        """Record exactly what the customer is being asked to share."""
        now = self._now()
        handover = Handover(
            id=uuid.uuid4().hex, conversation_id=conversation_id, kind=kind, status="offered",
            account_id=customer and customer.account_id, name=customer and customer.name,
            phone=customer.phone if customer and kind == "callback" else None,
            summary=summary, created_at=now, expires_at=now + OFFER_LIFETIME,
        )
        self.close_offers(conversation_id)
        self._store.add_handover(handover)
        return handover

    def open_offer(self, conversation_id: str) -> Handover | None:
        handover = self._store.handover_in(conversation_id, ("offered",))
        return handover if handover and self._now() < handover.expires_at else None

    def close_offers(self, conversation_id: str) -> None:
        if handover := self._store.handover_in(conversation_id, ("offered",)):
            self._move(handover, "closed")

    def agree(self, handover: Handover) -> bool:
        """Join the queue. False if nobody can take the chat any more."""
        if handover.kind == "chat" and not (self.is_open() and self.has_room()):
            self._move(handover, "closed")
            return False
        status = "waiting" if handover.kind == "chat" else "requested"
        return self._move(handover, status, queued_at=self._now())

    def callback_for(self, account_id: str) -> Handover | None:
        waiting = self._store.handovers_with(("requested",))
        return next((h for h in waiting if h.account_id == account_id), None)

    def live(self, conversation_id: str) -> Handover | None:
        """The handover that keeps the assistant quiet, if there is one."""
        return self._store.handover_in(conversation_id, LIVE)

    def position(self, handover: Handover) -> int:
        waiting = [h.id for h in self._store.handovers_with(("waiting",))]
        return waiting.index(handover.id) + 1 if handover.id in waiting else 1

    def from_customer(self, handover: Handover, message_id: str, text: str) -> bool:
        """Pass a message on. False if the chat ended in the meantime."""
        return self._write(handover, f"customer:{message_id}", "customer", text)

    def leave(self, handover: Handover) -> None:
        while handover.status in LIVE and not self._move(handover, "ended"):
            handover = self._store.get_handover(handover.id)

    def updates(self, conversation_id: str, after: int = 0) -> list[DeskMessage]:
        """What the desk has said in this chat."""
        return [m for m in self._store.desk_messages(conversation_id, after) if m.author != "customer"]

    # The agent's side

    def check_in(self) -> list[tuple[Handover, list[DeskMessage]]]:
        """Show that somebody is at the desk, and return the open work."""
        self._store.set_desk_seen(self._now())
        return [
            (h, [m for m in self._store.desk_messages(h.conversation_id) if m.handover_id == h.id])
            for h in self._store.handovers_with((*LIVE, "requested"))
        ]

    def accept(self, handover_id: str, agent: str) -> bool:
        handover = self._get(handover_id)
        if handover.status != "waiting" or not self._move(handover, "active", agent=agent):
            raise WrongStatus
        self._write(handover, "accepted", "system", f"{agent} has joined the chat.")
        return self.notify(handover.conversation_id)

    def from_agent(self, handover_id: str, message_id: str, text: str) -> bool:
        """Returns whether it was delivered. Resending with the same ID is safe."""
        handover = self._get(handover_id)
        if handover.status != "active" or not self._write(
            handover, f"agent:{message_id}", handover.agent, text
        ):
            raise WrongStatus
        return self.notify(handover.conversation_id)

    def end(self, handover_id: str) -> bool:
        handover = self._get(handover_id)
        if handover.kind == "callback":
            if handover.status != "requested" or not self._move(handover, "ended"):
                raise WrongStatus
            return True
        if handover.status != "active":
            raise WrongStatus
        self._write(handover, "ended", "system", ENDED)
        if not self._move(handover, "ended"):
            raise WrongStatus
        return self.notify(handover.conversation_id)

    # Records

    def _get(self, handover_id: str) -> Handover:
        handover = self._store.get_handover(handover_id)
        if handover is None:
            raise HandoverNotFound
        return handover

    def _write(self, handover: Handover, key: str, author: str, text: str) -> bool:
        return self._store.add_desk_message(handover.id, key, author, text, self._now())

    def _move(self, handover: Handover, status: str, **changes) -> bool:
        changed = handover.model_copy(update={"status": status, **changes})
        return self._store.change_handover(changed, expected=handover.status)
