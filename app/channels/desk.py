"""The agent desk's API. Agents share one token until staff sign-in exists."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, StringConstraints

from app.channels.admin import token_matches
from app.services.handover import HandoverNotFound, HandoverService, WrongStatus
from app.storage.base import DeskMessage, Handover

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]


class Accept(BaseModel):
    agent: Name


class AgentMessage(BaseModel):
    message_id: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class DeskItem(Handover):
    messages: list[DeskMessage]


class DeskOut(BaseModel):
    handovers: list[DeskItem]


class Delivered(BaseModel):
    delivered: bool


def build_desk_router(handovers: HandoverService, agent_token: str | None) -> APIRouter:
    def require_agent(authorization: Annotated[str, Header()] = "") -> None:
        if not token_matches(authorization, agent_token):
            raise HTTPException(403, "Agent access required")

    router = APIRouter(prefix="/v1/desk", dependencies=[Depends(require_agent)])

    @router.post("/checkin", response_model_exclude_none=True)
    def check_in() -> DeskOut:
        return DeskOut(handovers=[
            DeskItem(**h.model_dump(), messages=messages) for h, messages in handovers.check_in()
        ])

    @router.post("/handovers/{handover_id}/accept")
    def accept(handover_id: str, body: Accept) -> Delivered:
        return act(lambda: handovers.accept(handover_id, body.agent))

    @router.post("/handovers/{handover_id}/messages")
    def write(handover_id: str, body: AgentMessage) -> Delivered:
        return act(lambda: handovers.from_agent(handover_id, body.message_id, body.text))

    @router.post("/handovers/{handover_id}/end")
    def end(handover_id: str) -> Delivered:
        return act(lambda: handovers.end(handover_id))

    def act(step) -> Delivered:
        try:
            return Delivered(delivered=step())
        except HandoverNotFound:
            raise HTTPException(404, "Chat not found")
        except WrongStatus:
            raise HTTPException(409, "This chat has moved on. Refresh the desk.")

    return router
