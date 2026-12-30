"""A stand-in for the telecom company's own API. Every account is invented.

Failures can be switched on: POST /faults {"read": "balance", "mode": "error"}.
Run it only on this computer.
"""

import json
import secrets
import time
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel

ACCOUNTS = Path(__file__).resolve().parent / "accounts.json"
TOKEN_SECONDS = 30 * 60
MAX_WRONG_PINS = 5
LOCK_SECONDS = 15 * 60
SLOW_SECONDS = 10  # longer than any caller should wait


class Login(BaseModel):
    phone: str
    pin: str


class Fault(BaseModel):
    read: Literal["balance", "invoices", "subscriptions"]
    mode: Literal["none", "error", "timeout"]


def create_app() -> FastAPI:
    accounts = {a["account_id"]: a for a in json.loads(ACCOUNTS.read_text(encoding="utf-8"))}
    by_phone = {a["phone"]: a for a in accounts.values()}
    tokens: dict[str, tuple[str, float]] = {}
    wrong_pins: dict[str, list[float]] = {}
    faults: dict[str, str] = {}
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
        token = secrets.token_urlsafe(32)
        tokens[token] = (account["account_id"], now + TOKEN_SECONDS)
        return {
            "token": token,
            **{k: account[k] for k in ("account_id", "account_type", "name", "phone")},
        }

    def own_account(account_id: str, authorization: Annotated[str, Header()] = "") -> dict:
        owner, expires = tokens.get(authorization.removeprefix("Bearer "), (None, 0))
        if owner is None or expires < time.monotonic():
            raise HTTPException(401, "Sign in again")
        if owner != account_id:
            raise HTTPException(403, "Not your account")
        return accounts[owner]

    Own = Annotated[dict, Depends(own_account)]

    def read(account: dict, name: str) -> dict:
        mode = faults.get(name)
        if mode == "timeout":
            time.sleep(SLOW_SECONDS)
        if mode == "error":
            raise HTTPException(500, "Simulated failure")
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

    @app.post("/faults")
    def set_fault(fault: Fault) -> dict:
        faults[fault.read] = fault.mode
        return faults

    return app
