import pytest
from fastapi.testclient import TestClient

from app.engine.conversation import Reply
from app.main import create_app
from app.storage.sqlite import SqliteReleaseStore, SqliteStore


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "chat.db"


@pytest.fixture
def make_client(db_path, tmp_path):
    """Build a client on the same database file each time, like a restart."""

    def build(responder=lambda *_: Reply(text="Noted.")):
        return TestClient(create_app(
            SqliteStore(db_path), responder, SqliteReleaseStore(tmp_path / "knowledge.db")
        ))

    return build


@pytest.fixture
def client(make_client):
    return make_client()


@pytest.fixture
def conversation_id(client):
    return client.post("/v1/conversations").json()["conversation_id"]
