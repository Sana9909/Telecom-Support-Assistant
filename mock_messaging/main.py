"""A stand-in for a messaging provider, with a page that acts as the customer's phone.

It signs events to the assistant's webhook, and accepts the assistant's replies.
Run it only on this computer.
"""

import hashlib
import hmac
import os
import time
import uuid
from pathlib import Path
from typing import Annotated, Literal

import httpx2
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

PAGE = Path(__file__).resolve().parent.parent / "web" / "phone.html"
WEBHOOK = "/v1/channels/messaging/webhook"


class Typed(BaseModel):
    phone: str
    text: str | None = None
    payload: str | None = None  # what a tapped button carries
    event_id: str | None = None


class Mode(BaseModel):
    mode: Literal["none", "error"]


class Outgoing(BaseModel):
    id: str
    to: str
    text: str
    buttons: list[dict[str, str]] = []


def signature(secret: str, timestamp: str, body: bytes) -> str:
    return hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


def create_app(
    secret: str | None = None, assistant: httpx2.Client | None = None,
    telecom: httpx2.Client | None = None,
) -> FastAPI:
    secret = secret or os.environ["MESSAGING_SECRET"]
    app = FastAPI(title="Mock messaging provider")
    app.state.assistant = assistant or httpx2.Client(
        base_url=os.getenv("ASSISTANT_URL", "http://127.0.0.1:8010"), timeout=30)
    telecom = telecom or httpx2.Client(
        base_url=os.getenv("TELECOM_URL", "http://127.0.0.1:8011"), timeout=5)
    received: list[Outgoing] = []
    fault = {"mode": "none"}

    @app.post("/messages")
    async def accept(
        request: Request, x_timestamp: Annotated[str, Header()], x_signature: Annotated[str, Header()]
    ) -> dict:
        """The provider's own send API."""
        body = await request.body()
        if not hmac.compare_digest(x_signature, signature(secret, x_timestamp, body)):
            raise HTTPException(403, "Bad signature")
        if fault["mode"] == "error":
            raise HTTPException(500, "Simulated failure")
        message = Outgoing.model_validate_json(body)
        if message.id not in {m.id for m in received}:
            received.append(message)
        return {"id": message.id}

    @app.post("/type")
    def type_message(typed: Typed) -> dict:
        """The customer sends a message or taps a button."""
        event = {
            "event_id": typed.event_id or uuid.uuid4().hex, "from": typed.phone,
            "type": "button" if typed.payload else "text",
            "text": typed.text, "payload": typed.payload,
        }
        body = httpx2.Request("POST", "http://x", json=event).content
        timestamp = str(int(time.time()))
        response = app.state.assistant.post(WEBHOOK, content=body, headers={
            "Content-Type": "application/json", "X-Timestamp": timestamp,
            "X-Signature": signature(secret, timestamp, body),
        })
        return {"status": response.status_code}

    @app.get("/inbox/{phone}")
    def inbox(phone: str) -> dict:
        sms = telecom.get(f"/sms/{phone}").json()["messages"]
        return {"messages": [m for m in received if m.to == phone], "sms": sms}

    @app.post("/faults")
    def set_fault(mode: Mode) -> dict:
        fault["mode"] = mode.mode
        return fault

    @app.get("/", include_in_schema=False)
    def page() -> FileResponse:
        return FileResponse(PAGE)

    return app
