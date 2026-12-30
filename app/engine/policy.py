"""Decides whether a customer may use a journey. The model never decides this."""

from app.storage.base import Customer

# Journeys that read an account, and the account type each needs (None: any).
ACCOUNT_READS = {"balance": "prepaid", "invoice": "postpaid", "subscriptions": None}


def refusal(journey: str, customer: Customer | None) -> str | None:
    """Why this journey cannot go ahead, or None if it can."""
    if journey not in ACCOUNT_READS:
        return None
    if customer is None:
        return "needs_sign_in"
    needed = ACCOUNT_READS[journey]
    if needed and customer.account_type != needed:
        return "wrong_account_type"
    return None
