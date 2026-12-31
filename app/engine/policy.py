"""Decides whether a customer may use a journey. The model never decides this."""

from app.storage.base import Customer

# Journeys that read an account, and the account type each needs (None: any).
ACCOUNT_READS = {"balance": "prepaid", "invoice": "postpaid", "subscriptions": None}
# Journeys that change an account. Each change also needs a confirmation.
ACCOUNT_ACTIONS = {"buy_bundle": "prepaid", "cancel_subscription": None}
_NEEDED = {**ACCOUNT_READS, **ACCOUNT_ACTIONS}


def refusal(journey: str, customer: Customer | None) -> str | None:
    """Why this journey cannot go ahead, or None if it can."""
    if journey not in _NEEDED:
        return None
    if customer is None:
        return "needs_sign_in"
    needed = _NEEDED[journey]
    if needed and customer.account_type != needed:
        return "wrong_account_type"
    return None
