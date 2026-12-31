"""Account changes, kept as records with a status.

    offered -> confirmed -> submitted -> completed, failed or unknown
    offered -> closed        unknown -> completed or failed

Every step is a conditional write, so only one request can take it, whichever
server handles it. Replies are worded from the stored status, never from what
the code hoped would happen.
"""

import hashlib
import secrets
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from pydantic import BaseModel

from app.services.telecom import (
    NotSent, OrderRejected, OutcomeUnknown, SignInExpired, TelecomClient, TelecomUnavailable,
)
from app.storage.base import Action, Customer, Store

# How long after sending an order it could still arrive. Until then, "no such
# order" does not prove that it failed.
LATE_ARRIVAL = timedelta(minutes=2)
UNSETTLED = ("confirmed", "submitted", "unknown")

REASONS = {
    "insufficient_credit": "You don't have enough credit.",
    "suspended": "Your line is suspended.",
    "not_eligible": "Your account can't buy data bundles.",
    "price_changed": "The price changed.",
    "not_subscribed": "You no longer have that subscription.",
    "unavailable": "The service didn't respond.",
    "signed_out": "Your sign-in ended. Please sign in again.",
}


class Offer(BaseModel):
    action: Action
    token: str  # given to the customer once; only its hash is stored


class NotEligible(Exception):
    pass


class NoSuchChoice(Exception):
    """Carries the (item, price) pairs that can be chosen instead."""

    def __init__(self, choices: list[tuple[str, Decimal]]):
        self.choices = choices


class InvalidToken(Exception):
    pass


class ActionNotFound(Exception):
    pass


class ActionService:
    def __init__(
        self, store: Store, telecom: TelecomClient,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc), minutes: int = 5,
    ):
        self._store = store
        self._telecom = telecom
        self._now = now
        self._lifetime = timedelta(minutes=minutes)

    # Offering

    def offer_bundle(self, customer: Customer, conversation_id: str, size: str | None) -> Offer:
        price = self._price(customer, "buy_bundle", size)
        return self._offer(customer, conversation_id, "buy_bundle", size, price)

    def offer_cancellation(self, customer: Customer, conversation_id: str, name: str) -> Offer:
        price = self._price(customer, "cancel_subscription", name)
        return self._offer(customer, conversation_id, "cancel_subscription", name, price)

    def subscriptions(self, customer: Customer) -> list[tuple[str, Decimal]]:
        return [(s.name, s.price) for s in self._telecom.subscriptions(customer).subscriptions]

    def _price(self, customer: Customer, kind: str, item: str | None) -> Decimal:
        """Today's price, if this customer may go ahead."""
        if kind == "cancel_subscription":
            choices = self.subscriptions(customer)
            for name, price in choices:
                if name == item:
                    return price
            raise NoSuchChoice(choices)
        offers = self._telecom.offers(customer).offers
        for offer in offers:
            if offer.bundle == item:
                if not offer.eligible:
                    raise NotEligible(offer.reason)
                return offer.price
        raise NoSuchChoice([(o.bundle, o.price) for o in offers])

    def _offer(self, customer, conversation_id, kind, item, price) -> Offer:
        now, token = self._now(), secrets.token_urlsafe(32)
        action = Action(
            id=uuid.uuid4().hex, conversation_id=conversation_id, account_id=customer.account_id,
            kind=kind, item=item, price=price, status="offered",
            created_at=now, expires_at=now + self._lifetime,
        )
        # Closes any earlier offer in this chat, so at most one is ever open.
        self._store.add_action(action, _hash(token))
        return Offer(action=action, token=token)

    # Answering an offer

    def live(self, conversation_id: str) -> Action | None:
        """The offer a "yes" would refer to, if there is one."""
        action = self._store.open_offer(conversation_id)
        return action if action and self._now() < action.expires_at else None

    def close_offers(self, conversation_id: str) -> None:
        if action := self._store.open_offer(conversation_id):
            self._move(action, "closed", reason="replaced")

    def confirm(self, token: str, customer: Customer, conversation_id: str) -> Action | Offer:
        return self.confirm_action(self._find(token, customer, conversation_id), customer)

    def decline(self, token: str, customer: Customer, conversation_id: str) -> Action:
        return self.decline_action(self._find(token, customer, conversation_id), customer)

    def decline_action(self, action: Action, customer: Customer) -> Action:
        if action.status != "offered":
            return self.status(action.id, customer)
        return self._move(action, "closed", reason="declined")

    def confirm_action(self, action: Action, customer: Customer) -> Action | Offer:
        """Carry out an offer. Returns a new offer if the price has changed."""
        if action.status != "offered":
            return self.status(action.id, customer)
        if self._now() >= action.expires_at:
            return self._move(action, "closed", reason="expired")
        if not self._claim(action, "confirmed"):
            return self.status(action.id, customer)
        action = self._store.get_action(action.id)

        try:
            price = self._price(customer, action.kind, action.item)
        except NotEligible as error:
            return self._move(action, "failed", reason=str(error))
        except NoSuchChoice:
            return self._move(action, "failed", reason="not_subscribed")
        except SignInExpired:
            return self._move(action, "failed", reason="signed_out")
        except TelecomUnavailable:
            return self._move(action, "failed", reason="unavailable")
        if price != action.price:
            self._move(action, "closed", reason="price_changed")
            return self._offer(
                customer, action.conversation_id, action.kind, action.item, price
            )
        if not self._claim(action, "submitted", submitted_at=self._now()):
            return self._store.get_action(action.id)
        return self._submit(self._store.get_action(action.id), customer)

    def _submit(self, action: Action, customer: Customer) -> Action:
        try:
            # The action ID is the idempotency key. This is sent once, ever.
            order = self._telecom.place_order(
                customer, action.id, action.kind, action.item, action.price
            )
        except OrderRejected as error:
            return self._move(action, "failed", reason=error.reason)
        except NotSent:
            return self._move(action, "failed", reason="unavailable")
        except SignInExpired:
            return self._move(action, "failed", reason="signed_out")
        except OutcomeUnknown:
            return self._settle(self._move(action, "unknown"), customer)
        return self._move(action, "completed", reference=order.reference)

    # Finding out what happened

    def status(self, action_id: str, customer: Customer) -> Action:
        """The true status, looked up again if it is not settled."""
        action = self._store.get_action(action_id)
        if action is None or action.account_id != customer.account_id:
            raise ActionNotFound
        if action.status == "confirmed" and self._now() - action.created_at > (
            self._lifetime + LATE_ARRIVAL
        ):
            # Stopped before sending. Moving it also prevents a late send.
            return self._move(action, "failed", reason="unavailable")
        if action.status in ("submitted", "unknown"):
            return self._settle(action, customer)
        return action

    def unsettled(self, customer: Customer, kind: str) -> Action | None:
        """An earlier request of this kind whose result is still not known."""
        for action in self._store.actions_with_status(customer.account_id, UNSETTLED):
            if action.kind == kind and self.status(action.id, customer).status in UNSETTLED:
                return self._store.get_action(action.id)
        return None

    def _settle(self, action: Action, customer: Customer) -> Action:
        try:
            order = self._telecom.find_order(customer, action.id)
        except (TelecomUnavailable, SignInExpired):
            return action
        if order:
            return self._move(action, "completed", reference=order.reference)
        if self._now() - action.submitted_at > LATE_ARRIVAL:
            return self._move(action, "failed", reason="unavailable")
        return action

    # Records

    def _find(self, token: str, customer: Customer, conversation_id: str) -> Action:
        action = self._store.find_action(_hash(token))
        if (
            action is None
            or action.account_id != customer.account_id
            or action.conversation_id != conversation_id
        ):
            raise InvalidToken
        return action

    def _claim(self, action: Action, status: str, **changes) -> bool:
        changed = action.model_copy(update={"status": status, **changes})
        return self._store.change_action(changed, expected=action.status)

    def _move(self, action: Action, status: str, **changes) -> Action:
        """Take a step, or accept the step another request took first."""
        self._claim(action, status, **changes)
        return self._store.get_action(action.id)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# Approved wording. Only "completed" may say that something was done.

def describe(action: Action) -> str:
    price, buying = f"${action.price:.2f}", action.kind == "buy_bundle"
    what = f"{action.item.upper()} of extra data" if buying else action.item
    if action.status == "offered":
        question = (
            f"{what} costs {price}, taken from your credit." if buying
            else f"This will stop {what}, which costs {price}."
        )
        minutes = round((action.expires_at - action.created_at).total_seconds() / 60)
        return (f"{question} Do you want to go ahead?\n\n"
                f"Use the buttons, or reply yes or no. This offer lasts {minutes} minutes.")
    if action.status == "completed":
        result = f"{what} was added for {price}." if buying else f"{what} was cancelled."
        return f"Done. {result}\nReference: {action.reference}"
    if action.status == "failed":
        return f"That didn't go through, and nothing was changed. {REASONS.get(action.reason, '')}".strip()
    if action.status == "closed":
        return {
            "declined": "OK, nothing was changed.",
            "expired": "That offer has expired, and nothing was changed. Ask again if you still want it.",
        }.get(action.reason, "That offer is no longer open, and nothing was changed.")
    if action.status == "unknown":
        return (f"I don't know yet whether your request went through: {what}. "
                "Please don't repeat it. Check the status in a few minutes.")
    return "Your request is being processed. I don't have a result yet."
