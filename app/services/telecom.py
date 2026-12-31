"""Client for the telecom company's API. Works with the mock or a real gateway
that offers the same calls."""

import logging
from datetime import date
from decimal import Decimal
from threading import BoundedSemaphore
from typing import Literal

import httpx2
from pydantic import BaseModel, ValidationError

from app.storage.base import Customer

log = logging.getLogger("app.telecom")

TIMEOUT_SECONDS = 3
READ_ATTEMPTS = 2
MAX_CONCURRENT = 20


class Balance(BaseModel):
    credit: Decimal
    data_left_gb: Decimal
    minutes_left: int
    valid_until: date


class Line(BaseModel):
    name: str
    amount: Decimal


class Invoice(BaseModel):
    invoice_id: str
    period: str
    issued_on: date
    due_on: date
    status: Literal["due", "paid", "overdue"]
    total: Decimal
    lines: list[Line]


class Subscription(BaseModel):
    name: str
    price: Decimal
    renews_on: date


class AccountData(BaseModel):
    account_id: str
    status: Literal["active", "suspended"]


class BalanceData(AccountData):
    balance: Balance


class InvoiceData(AccountData):
    invoices: list[Invoice]  # newest first


class SubscriptionData(AccountData):
    subscriptions: list[Subscription]


class BundleOffer(BaseModel):
    bundle: str
    price: Decimal
    eligible: bool
    reason: str | None = None


class OfferData(AccountData):
    offers: list[BundleOffer]


class Order(BaseModel):
    account_id: str
    reference: str


class Rejection(BaseModel):
    detail: str


class TelecomUnavailable(Exception):
    pass


class NotSent(TelecomUnavailable):
    """The request never reached the API, so it cannot have had any effect."""


class OutcomeUnknown(Exception):
    """An order was sent, but there is no clear answer. Never resend it."""


class OrderRejected(Exception):
    def __init__(self, reason: str):
        self.reason = reason


class SignInExpired(Exception):
    pass


class SignInRefused(Exception):
    pass


class SignInLocked(Exception):
    pass


class TelecomClient:
    def __init__(self, http: httpx2.Client):
        self._http = http
        self._slots = BoundedSemaphore(MAX_CONCURRENT)

    @classmethod
    def at(cls, base_url: str) -> "TelecomClient":
        return cls(httpx2.Client(base_url=base_url, timeout=TIMEOUT_SECONDS))

    def sign_in(self, phone: str, pin: str) -> Customer:
        # Not retried: a repeat could count as another wrong PIN.
        response = self._call("POST", "/login", json={"phone": phone, "pin": pin})
        if response.status_code == 401:
            raise SignInRefused
        if response.status_code == 429:
            raise SignInLocked
        return self._parse(response, Customer)

    def send_code(self, phone: str) -> None:
        """Text a one-time code to this number, if it has an account."""
        response = self._call("POST", "/codes", json={"phone": phone})
        if response.status_code == 429:
            raise SignInLocked
        if response.status_code != 202:
            log.error("telecom_failed status=%d", response.status_code)
            raise TelecomUnavailable

    def sign_in_with_code(self, phone: str, code: str) -> Customer:
        response = self._call("POST", "/login/code", json={"phone": phone, "code": code})
        if response.status_code == 401:
            raise SignInRefused
        if response.status_code == 429:
            raise SignInLocked
        return self._parse(response, Customer)

    def balance(self, customer: Customer) -> BalanceData:
        return self._read(customer, "balance", BalanceData)

    def invoices(self, customer: Customer) -> InvoiceData:
        return self._read(customer, "invoices", InvoiceData)

    def subscriptions(self, customer: Customer) -> SubscriptionData:
        return self._read(customer, "subscriptions", SubscriptionData)

    def offers(self, customer: Customer) -> OfferData:
        return self._read(customer, "offers", OfferData)

    def place_order(
        self, customer: Customer, key: str, kind: str, item: str, price: Decimal
    ) -> Order:
        """Send an order once. The API runs each key at most once."""
        try:
            response = self._call(
                "POST", f"/accounts/{customer.account_id}/orders",
                headers={**self._auth(customer), "Idempotency-Key": key},
                json={"kind": kind, "item": item, "price": str(price)},
            )
            if response.status_code == 401:
                raise SignInExpired
            if response.status_code == 409:
                raise OrderRejected(self._parse(response, Rejection, status=409).detail)
            return self._own(customer, self._parse(response, Order), "orders")
        except NotSent:
            raise
        except TelecomUnavailable:
            raise OutcomeUnknown from None

    def find_order(self, customer: Customer, key: str) -> Order | None:
        """The order sent with this key, or None if the API has not seen it."""
        response = self._call(
            "GET", f"/accounts/{customer.account_id}/orders/{key}", headers=self._auth(customer)
        )
        if response.status_code == 401:
            raise SignInExpired
        if response.status_code == 404:
            return None
        return self._own(customer, self._parse(response, Order), "orders")

    @staticmethod
    def _auth(customer: Customer) -> dict[str, str]:
        return {"Authorization": f"Bearer {customer.token}"}

    @staticmethod
    def _own(customer: Customer, data, name: str):
        # The API checks ownership too. Never use data it returns by mistake.
        if data.account_id != customer.account_id:
            log.error("telecom_wrong_account call=%s", name)
            raise TelecomUnavailable
        return data

    def _read(self, customer: Customer, name: str, model):
        url = f"/accounts/{customer.account_id}/{name}"
        for attempt in range(1, READ_ATTEMPTS + 1):
            try:
                response = self._call("GET", url, headers=self._auth(customer))
                if response.status_code == 401:
                    raise SignInExpired
                data = self._parse(response, model)
                break
            except TelecomUnavailable:
                if attempt == READ_ATTEMPTS:
                    raise
        return self._own(customer, data, name)

    def _call(self, method: str, url: str, **options) -> httpx2.Response:
        if not self._slots.acquire(timeout=TIMEOUT_SECONDS):
            log.error("telecom_busy")
            raise NotSent
        try:
            return self._http.request(method, url, **options)
        except (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout) as error:
            log.error("telecom_not_reached error=%s", type(error).__name__)
            raise NotSent from None
        except httpx2.HTTPError as error:
            log.error("telecom_failed error=%s", type(error).__name__)
            raise TelecomUnavailable from None
        finally:
            self._slots.release()

    @staticmethod
    def _parse(response: httpx2.Response, model, status: int = 200):
        if response.status_code != status:
            log.error("telecom_failed status=%d", response.status_code)
            raise TelecomUnavailable
        try:
            return model.model_validate_json(response.content)
        except ValidationError:
            log.error("telecom_bad_response model=%s", model.__name__)
            raise TelecomUnavailable from None
