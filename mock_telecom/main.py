"""A stand-in for the telecom company's own API. Every account is invented.

Failures can be switched on: POST /faults {"read": "balance", "mode": "error"}.
Run it only on this computer.
"""

import json
import secrets
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel

ACCOUNTS = Path(__file__).resolve().parent / "accounts.json"
TOKEN_SECONDS = 30 * 60
MAX_WRONG_PINS = 5
LOCK_SECONDS = 15 * 60
CODE_SECONDS = 5 * 60
MAX_CODES = 5  # per number, in LOCK_SECONDS
SLOW_SECONDS = 10  # longer than any caller should wait


class Login(BaseModel):
    phone: str
    pin: str


class CodeRequest(BaseModel):
    phone: str


class CodeLogin(BaseModel):
    phone: str
    code: str


class Fault(BaseModel):
    read: Literal[
        "balance", "invoices", "subscriptions", "offers", "orders", "order_status", "codes"
    ]
    # "lost" is for orders: the order goes through, but its reply never arrives.
    mode: Literal["none", "error", "timeout", "lost"]


class NewOrder(BaseModel):
    kind: Literal["buy_bundle", "cancel_subscription"]
    item: str
    price: Decimal


class Price(BaseModel):
    bundle: str
    price: Decimal


def create_app() -> FastAPI:
    accounts = {a["account_id"]: a for a in json.loads(ACCOUNTS.read_text(encoding="utf-8"))}
    by_phone = {a["phone"]: a for a in accounts.values()}
    tokens: dict[str, tuple[str, float]] = {}
    wrong_pins: dict[str, list[float]] = {}
    wrong_codes: dict[str, list[float]] = {}
    codes: dict[str, tuple[str, float]] = {}
    codes_sent: dict[str, list[float]] = {}
    sms: dict[str, list[dict]] = {}
    faults: dict[str, str] = {}
    prices = {b: Decimal(p) for b, p in
              {"1gb": "3.00", "2gb": "5.00", "5gb": "9.00", "10gb": "15.00"}.items()}
    orders: dict[tuple[str, str], dict] = {}
    ordering = threading.Lock()
    app = FastAPI(title="Mock telecom API")

    @app.post("/login")
    def login(body: Login) -> dict:
        now = time.monotonic()
        recent = [t for t in wrong_pins.get(body.phone, []) if now - t < LOCK_SECONDS]
        if len(recent) >= MAX_WRONG_PINS:
            raise HTTPException(429, "Too many attempts")
        account = by_phone.get(body.phone)
        if not account or not secrets.compare_digest(account["pin"].encode(), body.pin.encode()):
            wrong_pins[body.phone] = [*recent, now]
            raise HTTPException(401, "Wrong phone number or PIN")
        wrong_pins.pop(body.phone, None)
        return sign_in(account)

    def sign_in(account: dict) -> dict:
        token = secrets.token_urlsafe(32)
        tokens[token] = (account["account_id"], time.monotonic() + TOKEN_SECONDS)
        return {
            "token": token,
            **{k: account[k] for k in ("account_id", "account_type", "name", "phone")},
        }

    def recently(times: list[float]) -> list[float]:
        return [t for t in times if time.monotonic() - t < LOCK_SECONDS]

    @app.post("/codes", status_code=202)
    def send_code(body: CodeRequest) -> dict:
        """Text a code to a customer. Says the same for an unknown number."""
        simulate("codes")
        sent = recently(codes_sent.get(body.phone, []))
        if len(sent) >= MAX_CODES:
            raise HTTPException(429, "Too many codes")
        codes_sent[body.phone] = [*sent, time.monotonic()]
        if body.phone in by_phone:
            code = f"{secrets.randbelow(10**6):06}"
            codes[body.phone] = (code, time.monotonic() + CODE_SECONDS)
            sms.setdefault(body.phone, []).append({"code": code})
        return {"status": "accepted"}

    @app.post("/login/code")
    def login_with_code(body: CodeLogin) -> dict:
        wrong = recently(wrong_codes.get(body.phone, []))
        if len(wrong) >= MAX_WRONG_PINS:
            raise HTTPException(429, "Too many attempts")
        code, expires = codes.get(body.phone, ("", 0))
        if time.monotonic() > expires or not secrets.compare_digest(code.encode(), body.code.encode()):
            wrong_codes[body.phone] = [*wrong, time.monotonic()]
            raise HTTPException(401, "Wrong code")
        del codes[body.phone]
        wrong_codes.pop(body.phone, None)
        return sign_in(by_phone[body.phone])

    @app.get("/sms/{phone}")
    def text_messages(phone: str) -> dict:
        """What the customer's phone received. Only a mock can offer this."""
        return {"messages": sms.get(phone, [])}

    def own_account(account_id: str, authorization: Annotated[str, Header()] = "") -> dict:
        owner, expires = tokens.get(authorization.removeprefix("Bearer "), (None, 0))
        if owner is None or expires < time.monotonic():
            raise HTTPException(401, "Sign in again")
        if owner != account_id:
            raise HTTPException(403, "Not your account")
        return accounts[owner]

    Own = Annotated[dict, Depends(own_account)]

    def simulate(name: str) -> None:
        mode = faults.get(name)
        if mode == "timeout":
            time.sleep(SLOW_SECONDS)
        if mode == "error":
            raise HTTPException(500, "Simulated failure")

    def problem(account: dict, bundle: str) -> str | None:
        if account["status"] == "suspended":
            return "suspended"
        if not account["bundle_eligible"] or "balance" not in account:
            return "not_eligible"
        if Decimal(account["balance"]["credit"]) < prices[bundle]:
            return "insufficient_credit"
        return None

    def carry_out(account: dict, order: NewOrder) -> None:
        """Change the account, or refuse with a reason."""
        if order.kind == "cancel_subscription":
            held = [s for s in account["subscriptions"] if s["name"] == order.item]
            if not held:
                raise HTTPException(409, "not_subscribed")
            if Decimal(held[0]["price"]) != order.price:
                raise HTTPException(409, "price_changed")
            account["subscriptions"].remove(held[0])
            return
        if order.item not in prices:
            raise HTTPException(409, "not_eligible")
        if reason := problem(account, order.item):
            raise HTTPException(409, reason)
        if prices[order.item] != order.price:
            raise HTTPException(409, "price_changed")
        balance = account["balance"]
        balance["credit"] = f"{Decimal(balance['credit']) - order.price:.2f}"
        size = Decimal(order.item.removesuffix("gb"))
        balance["data_left_gb"] = str(Decimal(balance["data_left_gb"]) + size)

    def read(account: dict, name: str) -> dict:
        simulate(name)
        if name not in account:
            raise HTTPException(404, f"This account has no {name}")
        return {k: account[k] for k in ("account_id", "status", name)}

    @app.get("/accounts/{account_id}/balance")
    def balance(account: Own) -> dict:
        return read(account, "balance")

    @app.get("/accounts/{account_id}/invoices")
    def invoices(account: Own) -> dict:
        return read(account, "invoices")

    @app.get("/accounts/{account_id}/subscriptions")
    def subscriptions(account: Own) -> dict:
        return read(account, "subscriptions")

    @app.get("/accounts/{account_id}/offers")
    def offers(account: Own) -> dict:
        simulate("offers")
        return {
            "account_id": account["account_id"], "status": account["status"],
            "offers": [
                {"bundle": b, "price": str(p), "eligible": not problem(account, b),
                 "reason": problem(account, b)}
                for b, p in prices.items()
            ],
        }

    @app.post("/accounts/{account_id}/orders")
    def place_order(
        account: Own, order: NewOrder, idempotency_key: Annotated[str, Header()]
    ) -> dict:
        simulate("orders")
        with ordering:
            key = (account["account_id"], idempotency_key)
            if key not in orders:
                carry_out(account, order)
                orders[key] = {
                    "account_id": account["account_id"],
                    "reference": f"ORD-{secrets.token_hex(4).upper()}",
                    "kind": order.kind, "item": order.item, "price": str(order.price),
                }
        if faults.get("orders") == "lost":
            raise HTTPException(504, "Simulated lost reply")
        return orders[key]

    @app.get("/accounts/{account_id}/orders")
    def list_orders(account: Own) -> dict:
        return {"orders": [o for (owner, _), o in orders.items() if owner == account["account_id"]]}

    @app.get("/accounts/{account_id}/orders/{key}")
    def find_order(account: Own, key: str) -> dict:
        simulate("order_status")
        if (account["account_id"], key) not in orders:
            raise HTTPException(404, "No such order")
        return orders[account["account_id"], key]

    @app.post("/prices")
    def set_price(new: Price) -> dict:
        prices[new.bundle] = new.price
        return prices

    @app.post("/faults")
    def set_fault(fault: Fault) -> dict:
        faults[fault.read] = fault.mode
        return faults

    return app
