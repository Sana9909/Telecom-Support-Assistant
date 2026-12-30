from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Cookie, HTTPException, Response
from pydantic import BaseModel, StringConstraints

from app.services.telecom import (
    SignInLocked, SignInRefused, TelecomClient, TelecomUnavailable,
)
from app.storage.base import Customer, Store

COOKIE = "session"
SessionCookie = Annotated[str | None, Cookie(alias=COOKIE)]
Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]


class SignIn(BaseModel):
    phone: Short
    pin: Short


class SessionOut(BaseModel):
    signed_in: bool
    name: str | None = None
    account_type: str | None = None


def _describe(customer: Customer | None) -> SessionOut:
    if customer is None:
        return SessionOut(signed_in=False)
    return SessionOut(signed_in=True, name=customer.name, account_type=customer.account_type)


def build_session_router(
    store: Store, telecom: TelecomClient, minutes: int, secure_cookie: bool
) -> APIRouter:
    router = APIRouter(prefix="/v1/session")

    @router.post("")
    def sign_in(body: SignIn, response: Response, session: SessionCookie = None) -> SessionOut:
        try:
            customer = telecom.sign_in(body.phone, body.pin)
        except SignInRefused:
            raise HTTPException(401, "Wrong phone number or PIN")
        except SignInLocked:
            raise HTTPException(429, "Too many attempts. Try again in 15 minutes.")
        except TelecomUnavailable:
            raise HTTPException(503, "Sign-in is unavailable. Try again shortly.")
        if session:
            store.delete_session(session)
        expires = datetime.now(timezone.utc) + timedelta(minutes=minutes)
        # A new token every time, never one the browser supplied.
        response.set_cookie(
            COOKIE, store.create_session(customer, expires),
            httponly=True, samesite="strict", secure=secure_cookie,
        )
        return _describe(customer)

    @router.get("")
    def who_am_i(session: SessionCookie = None) -> SessionOut:
        return _describe(store.get_session(session))

    @router.delete("", status_code=204)
    def sign_out(response: Response, session: SessionCookie = None) -> None:
        if session:
            store.delete_session(session)
        response.delete_cookie(COOKIE)

    return router
