from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, StringConstraints

from app.channels.session import SessionCookie
from app.engine.conversation import (
    Choice, ConversationEngine, ConversationNotFound, MessageIdReused, SignInRequired,
)
from app.services.handover import HandoverService
from app.storage.base import DeskMessage, Store, Turn


class MessageIn(BaseModel):
    message_id: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class SelectionIn(BaseModel):
    message_id: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    token: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    choice: Choice


class ConversationOut(BaseModel):
    conversation_id: str


class UpdatesOut(BaseModel):
    """What the support team has said, and whether they still have the chat."""

    messages: list[DeskMessage]
    status: str | None
    agent: str | None = None


class HistoryOut(BaseModel):
    turns: list[Turn]


def build_router(
    engine: ConversationEngine, store: Store, handovers: HandoverService
) -> APIRouter:
    router = APIRouter(prefix="/v1/conversations")

    @router.post("", status_code=201)
    def start_conversation() -> ConversationOut:
        return ConversationOut(conversation_id=store.create_conversation())

    @router.get("/{conversation_id}")
    def get_history(conversation_id: str, session: SessionCookie = None) -> HistoryOut:
        try:
            return HistoryOut(turns=engine.history(conversation_id, store.get_session(session)))
        except ConversationNotFound:
            raise HTTPException(404, "Conversation not found")
        except SignInRequired:
            raise HTTPException(401, "Sign in to open this conversation")

    @router.get("/{conversation_id}/updates")
    def get_updates(
        conversation_id: str, after: int = 0, session: SessionCookie = None
    ) -> UpdatesOut:
        try:
            engine.check_access(conversation_id, store.get_session(session))
        except ConversationNotFound:
            raise HTTPException(404, "Conversation not found")
        except SignInRequired:
            raise HTTPException(401, "Sign in to open this conversation")
        live = handovers.live(conversation_id)  # first, so no last message is missed
        return UpdatesOut(
            messages=handovers.updates(conversation_id, after),
            status=live and live.status, agent=live and live.agent,
        )

    @router.post("/{conversation_id}/messages")
    def send_message(
        conversation_id: str, message: MessageIn, response: Response,
        session: SessionCookie = None,
    ) -> Turn:
        return answer(response, lambda: engine.handle(
            conversation_id, message.message_id, message.text, store.get_session(session)
        ))

    @router.post("/{conversation_id}/selections")
    def select(
        conversation_id: str, selection: SelectionIn, response: Response,
        session: SessionCookie = None,
    ) -> Turn:
        return answer(response, lambda: engine.select(
            conversation_id, selection.message_id, selection.token, selection.choice,
            store.get_session(session),
        ))

    def answer(response: Response, take: Callable[[], Turn]) -> Turn:
        try:
            turn = take()
        except ConversationNotFound:
            raise HTTPException(404, "Conversation not found")
        except SignInRequired:
            raise HTTPException(401, "Sign in to continue this conversation")
        except MessageIdReused:
            raise HTTPException(409, "This message ID was already used for different text")
        response.headers["X-Trace-Id"] = turn.trace_id
        return turn

    return router
