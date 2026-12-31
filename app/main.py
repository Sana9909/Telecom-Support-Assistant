import logging
import os
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse

from app.channels.actions import build_action_router
from app.channels.admin import build_admin_router
from app.channels.desk import build_desk_router
from app.channels.messaging import MessagingChannel, build_messaging_router
from app.channels.session import build_session_router
from app.channels.web import build_router
from app.engine.assistant import Assistant
from app.engine.conversation import ConversationEngine, Responder
from app.services.accounts import AccountService
from app.services.actions import ActionService
from app.services.handover import HandoverService
from app.services.knowledge import KnowledgeService
from app.services.messaging import MessagingClient
from app.services.telecom import TelecomClient
from app.storage.base import Store
from app.storage.releases import ReleaseStore
from app.storage.sqlite import SqliteReleaseStore, SqliteStore

ROOT = Path(__file__).resolve().parent.parent


def default_release_store() -> ReleaseStore:
    return SqliteReleaseStore(os.getenv("KNOWLEDGE_DB_PATH", ROOT / "data" / "knowledge.db"))


def create_app(
    store: Store | None = None,
    responder: Responder | None = None,
    releases: ReleaseStore | None = None,
    admin_token: str | None = None,
    documents: Path | None = None,
    telecom: TelecomClient | None = None,
    session_minutes: int = 30,
    confirm_minutes: int = 5,
    agent_token: str | None = None,
    messaging_secret: str | None = None,
    messaging: MessagingClient | None = None,
    clock: Callable[[], datetime] | None = None,
) -> FastAPI:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    store = store or SqliteStore(os.getenv("CHAT_DB_PATH", ROOT / "data" / "chat.db"))
    releases = releases or default_release_store()
    if admin_token is None:
        admin_token = os.getenv("ADMIN_TOKEN")
    telecom = telecom or TelecomClient.at(os.getenv("TELECOM_URL", "http://127.0.0.1:8011"))
    actions = ActionService(store, telecom, minutes=confirm_minutes)
    handovers = HandoverService(store, clock)
    responder = responder or Assistant(
        KnowledgeService(releases), AccountService(telecom), actions, handovers, store
    )
    engine = ConversationEngine(store, responder, handovers)
    agent_token = agent_token or os.getenv("AGENT_TOKEN")
    messaging_secret = messaging_secret or os.getenv("MESSAGING_SECRET")
    if messaging is None:
        url = os.getenv("MESSAGING_URL", "http://127.0.0.1:8012")
        messaging = MessagingClient.at(url, messaging_secret or "")
    channel = MessagingChannel(engine, store, telecom, handovers, messaging, session_minutes)
    handovers.notify = channel.push
    # Set COOKIE_SECURE=1 wherever the site is served over HTTPS.
    secure_cookie = os.getenv("COOKIE_SECURE") == "1"

    app = FastAPI(title="Telecom support assistant")
    app.include_router(build_router(engine, store, handovers))
    app.include_router(build_session_router(store, telecom, session_minutes, secure_cookie))
    app.include_router(build_action_router(actions, store))
    app.include_router(build_desk_router(handovers, agent_token))
    app.include_router(build_messaging_router(channel, messaging_secret))
    app.include_router(build_admin_router(releases, admin_token, documents))

    @app.get("/", include_in_schema=False)
    def chat_page() -> FileResponse:
        return FileResponse(ROOT / "web" / "index.html")

    @app.get("/desk", include_in_schema=False)
    def desk_page() -> FileResponse:
        return FileResponse(ROOT / "web" / "desk.html")

    return app
