import secrets
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Body, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from app.storage.releases import Release, ReleaseNotFound, ReleaseStore, Skipped, Text
from knowledge.ingest import publish


def token_matches(authorization: str, token: str | None) -> bool:
    """With no token configured, nobody gets in."""
    expected = f"Bearer {token}".encode()
    return bool(token) and secrets.compare_digest(authorization.encode(), expected)


class Publish(BaseModel):
    action: Literal["publish"]
    approver: Text


class Rollback(BaseModel):
    action: Literal["rollback"]
    release_id: str


class ReleaseOut(BaseModel):
    release_id: str
    approver: str
    documents: int
    skipped: list[Skipped]


def _summary(release: Release) -> ReleaseOut:
    return ReleaseOut(
        release_id=release.release_id,
        approver=release.approver,
        documents=len(release.documents),
        skipped=release.skipped,
    )


def build_admin_router(
    releases: ReleaseStore, admin_token: str | None, documents: Path | None
) -> APIRouter:
    def require_admin(authorization: Annotated[str, Header()] = "") -> None:
        if not token_matches(authorization, admin_token):
            raise HTTPException(403, "Admin access required")

    router = APIRouter(prefix="/v1/knowledge", dependencies=[Depends(require_admin)])

    @router.post("/releases")
    def change_release(
        request: Annotated[Publish | Rollback, Field(discriminator="action"), Body()],
    ) -> ReleaseOut:
        if isinstance(request, Publish):
            try:
                return _summary(publish(releases, request.approver, documents))
            except ValueError as error:
                raise HTTPException(422, str(error))
        try:
            releases.activate(request.release_id)
        except ReleaseNotFound:
            raise HTTPException(404, "Release not found")
        return _summary(releases.get(request.release_id))

    return router
