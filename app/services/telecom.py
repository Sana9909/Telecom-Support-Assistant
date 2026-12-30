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


class TelecomUnavailable(Exception):
    pass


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

    def balance(self, customer: Customer) -> BalanceData:
        return self._read(customer, "balance", BalanceData)

    def invoices(self, customer: Customer) -> InvoiceData:
        return self._read(customer, "invoices", InvoiceData)

    def subscriptions(self, customer: Customer) -> SubscriptionData:
        return self._read(customer, "subscriptions", SubscriptionData)

    def _read(self, customer: Customer, name: str, model):
        url = f"/accounts/{customer.account_id}/{name}"
        headers = {"Authorization": f"Bearer {customer.token}"}
        for attempt in range(1, READ_ATTEMPTS + 1):
            try:
                response = self._call("GET", url, headers=headers)
                if response.status_code == 401:
                    raise SignInExpired
                data = self._parse(response, model)
                break
            except TelecomUnavailable:
                if attempt == READ_ATTEMPTS:
                    raise
        # The API checks ownership too. Never show data it returns by mistake.
        if data.account_id != customer.account_id:
            log.error("telecom_wrong_account read=%s", name)
            raise TelecomUnavailable
        return data

    def _call(self, method: str, url: str, **options) -> httpx2.Response:
        if not self._slots.acquire(timeout=TIMEOUT_SECONDS):
            log.error("telecom_busy")
            raise TelecomUnavailable
        try:
            return self._http.request(method, url, **options)
        except httpx2.HTTPError as error:
            log.error("telecom_failed error=%s", type(error).__name__)
            raise TelecomUnavailable from None
        finally:
            self._slots.release()

    @staticmethod
    def _parse(response: httpx2.Response, model):
        if response.status_code != 200:
            log.error("telecom_failed status=%d", response.status_code)
            raise TelecomUnavailable
        try:
            return model.model_validate_json(response.content)
        except ValidationError:
            log.error("telecom_bad_response model=%s", model.__name__)
            raise TelecomUnavailable from None
