from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.channels.session import SessionCookie
from app.services.actions import ActionNotFound, ActionService, describe
from app.storage.base import Store


class ActionOut(BaseModel):
    id: str
    kind: str
    item: str
    price: str
    status: str
    reference: str | None
    message: str


def build_action_router(actions: ActionService, store: Store) -> APIRouter:
    router = APIRouter(prefix="/v1/actions")

    @router.get("/{action_id}")
    def get_action(action_id: str, session: SessionCookie = None) -> ActionOut:
        customer = store.get_session(session)
        if customer is None:
            raise HTTPException(401, "Sign in to see this request")
        try:
            action = actions.status(action_id, customer)
        except ActionNotFound:
            raise HTTPException(404, "Request not found")
        return ActionOut(
            id=action.id, kind=action.kind, item=action.item, price=f"{action.price:.2f}",
            status=action.status, reference=action.reference, message=describe(action),
        )

    return router
