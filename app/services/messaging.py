"""Signing, checking and sending for the messaging provider."""

import hashlib
import hmac
import json
import logging
import time

import httpx2

log = logging.getLogger("app.messaging")

TIMEOUT_SECONDS = 3
MAX_AGE_SECONDS = 300


def _sign(secret: str, timestamp: str, body: bytes) -> str:
    return hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


def is_genuine(secret: str | None, timestamp: str, signature: str, body: bytes) -> bool:
    """Whether the provider sent this, and recently. With no secret, nothing is."""
    if not secret or not timestamp.isdecimal() or len(timestamp) > 12:
        return False
    if abs(time.time() - int(timestamp)) > MAX_AGE_SECONDS:
        return False
    return hmac.compare_digest(signature.encode(), _sign(secret, timestamp, body).encode())


class MessagingClient:
    def __init__(self, http: httpx2.Client, secret: str):
        self._http = http
        self._secret = secret

    @classmethod
    def at(cls, base_url: str, secret: str) -> "MessagingClient":
        return cls(httpx2.Client(base_url=base_url, timeout=TIMEOUT_SECONDS), secret)

    def send(self, message_id: str, to: str, text: str, buttons: list[dict[str, str]]) -> bool:
        """The provider shows each message ID once, so sending again is safe."""
        body = json.dumps({"id": message_id, "to": to, "text": text, "buttons": buttons}).encode()
        timestamp = str(int(time.time()))
        try:
            response = self._http.post("/messages", content=body, headers={
                "Content-Type": "application/json", "X-Timestamp": timestamp,
                "X-Signature": _sign(self._secret, timestamp, body),
            })
        except httpx2.HTTPError as error:
            log.error("messaging_failed error=%s", type(error).__name__)
            return False
        if response.status_code != 200:
            log.error("messaging_failed status=%d", response.status_code)
        return response.status_code == 200
