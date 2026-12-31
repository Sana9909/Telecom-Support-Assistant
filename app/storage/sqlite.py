import hashlib
import secrets
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from app.storage.base import Action, Customer, Topic, Turn
from app.storage.releases import Release, ReleaseNotFound

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS turns (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL REFERENCES conversations(id),
    message_id TEXT NOT NULL,
    body TEXT NOT NULL,
    UNIQUE (conversation_id, message_id)
);
CREATE TABLE IF NOT EXISTS owners (
    conversation_id TEXT PRIMARY KEY REFERENCES conversations(id),
    account_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    expires_at REAL NOT NULL,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS actions (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id),
    account_id TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS actions_by_conversation ON actions (conversation_id, status);
CREATE INDEX IF NOT EXISTS actions_by_account ON actions (account_id, status);
CREATE TABLE IF NOT EXISTS topics (
    conversation_id TEXT PRIMARY KEY REFERENCES conversations(id),
    body TEXT NOT NULL
);
"""


RELEASE_SCHEMA = """
CREATE TABLE IF NOT EXISTS releases (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS active_release (
    only_row INTEGER PRIMARY KEY CHECK (only_row = 1),
    release_id TEXT NOT NULL REFERENCES releases(id)
);
"""


class _Database:
    schema: str

    def __init__(self, path: Path | str):
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript(self.schema)

    @contextmanager
    def _connect(self):
        # One short-lived connection per call keeps this safe across threads.
        db = sqlite3.connect(self._path, timeout=10)
        try:
            db.execute("PRAGMA foreign_keys = ON")
            with db:
                yield db
        finally:
            db.close()


class SqliteStore(_Database):
    schema = SCHEMA

    def create_conversation(self) -> str:
        conversation_id = uuid.uuid4().hex
        with self._connect() as db:
            db.execute(
                "INSERT INTO conversations VALUES (?, ?)",
                (conversation_id, datetime.now(timezone.utc).isoformat()),
            )
        return conversation_id

    def conversation_exists(self, conversation_id: str) -> bool:
        with self._connect() as db:
            row = db.execute("SELECT 1 FROM conversations WHERE id = ?", (conversation_id,))
            return row.fetchone() is not None

    def get_turn(self, conversation_id: str, message_id: str) -> Turn | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT body FROM turns WHERE conversation_id = ? AND message_id = ?",
                (conversation_id, message_id),
            ).fetchone()
        return Turn.model_validate_json(row[0]) if row else None

    def get_topic(self, conversation_id: str) -> Topic:
        with self._connect() as db:
            row = db.execute(
                "SELECT body FROM topics WHERE conversation_id = ?", (conversation_id,)
            ).fetchone()
        return Topic.model_validate_json(row[0]) if row else Topic()

    def save_turn(self, conversation_id: str, turn: Turn, topic: Topic | None = None) -> Turn:
        with self._connect() as db:
            added = db.execute(
                "INSERT INTO turns (conversation_id, message_id, body) VALUES (?, ?, ?) "
                "ON CONFLICT (conversation_id, message_id) DO NOTHING",
                (conversation_id, turn.message_id, turn.model_dump_json(exclude={"confirmation"})),
            ).rowcount
            if added and topic is not None:
                db.execute(
                    "INSERT OR REPLACE INTO topics VALUES (?, ?)",
                    (conversation_id, topic.model_dump_json()),
                )
            row = db.execute(
                "SELECT body FROM turns WHERE conversation_id = ? AND message_id = ?",
                (conversation_id, turn.message_id),
            ).fetchone()
        return Turn.model_validate_json(row[0])

    def owner(self, conversation_id: str) -> str | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT account_id FROM owners WHERE conversation_id = ?", (conversation_id,)
            ).fetchone()
        return row[0] if row else None

    def claim(self, conversation_id: str, account_id: str) -> str:
        with self._connect() as db:
            db.execute("INSERT OR IGNORE INTO owners VALUES (?, ?)", (conversation_id, account_id))
        return self.owner(conversation_id)

    def add_action(self, action: Action, token_hash: str) -> None:
        with self._connect() as db:
            # Take the write lock first, so two offers cannot both stay open.
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT body FROM actions WHERE conversation_id = ? AND status = 'offered'",
                (action.conversation_id,),
            ).fetchall()
            for (body,) in rows:
                old = Action.model_validate_json(body).model_copy(
                    update={"status": "closed", "reason": "replaced"}
                )
                db.execute(
                    "UPDATE actions SET status = ?, body = ? WHERE id = ?",
                    (old.status, old.model_dump_json(), old.id),
                )
            db.execute(
                "INSERT INTO actions VALUES (?, ?, ?, ?, ?, ?)",
                (action.id, action.conversation_id, action.account_id, token_hash,
                 action.status, action.model_dump_json()),
            )

    def get_action(self, action_id: str) -> Action | None:
        return self._one_action("id = ?", action_id)

    def find_action(self, token_hash: str) -> Action | None:
        return self._one_action("token_hash = ?", token_hash)

    def open_offer(self, conversation_id: str) -> Action | None:
        return self._one_action("status = 'offered' AND conversation_id = ?", conversation_id)

    def _one_action(self, where: str, value: str) -> Action | None:
        with self._connect() as db:
            row = db.execute(f"SELECT body FROM actions WHERE {where}", (value,)).fetchone()
        return Action.model_validate_json(row[0]) if row else None

    def actions_with_status(self, account_id: str, statuses: tuple[str, ...]) -> list[Action]:
        marks = ", ".join("?" * len(statuses))
        with self._connect() as db:
            rows = db.execute(
                f"SELECT body FROM actions WHERE account_id = ? AND status IN ({marks})",
                (account_id, *statuses),
            ).fetchall()
        return [Action.model_validate_json(row[0]) for row in rows]

    def change_action(self, action: Action, expected: str) -> bool:
        with self._connect() as db:
            changed = db.execute(
                "UPDATE actions SET status = ?, body = ? WHERE id = ? AND status = ?",
                (action.status, action.model_dump_json(), action.id, expected),
            ).rowcount
        return changed == 1

    def create_session(self, customer: Customer, expires: datetime) -> str:
        token = secrets.token_urlsafe(32)
        with self._connect() as db:
            db.execute("DELETE FROM sessions WHERE expires_at <= ?", (_now(),))
            db.execute(
                "INSERT INTO sessions VALUES (?, ?, ?)",
                (_hash(token), expires.timestamp(), customer.model_dump_json()),
            )
        return token

    def get_session(self, token: str | None) -> Customer | None:
        if not token:
            return None
        with self._connect() as db:
            row = db.execute(
                "SELECT body FROM sessions WHERE token_hash = ? AND expires_at > ?",
                (_hash(token), _now()),
            ).fetchone()
        return Customer.model_validate_json(row[0]) if row else None

    def delete_session(self, token: str) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (_hash(token),))

    def list_turns(self, conversation_id: str) -> list[Turn]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT body FROM turns WHERE conversation_id = ? ORDER BY seq",
                (conversation_id,),
            ).fetchall()
        return [Turn.model_validate_json(row[0]) for row in rows]


def _now() -> float:
    return datetime.now(timezone.utc).timestamp()


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class SqliteReleaseStore(_Database):
    schema = RELEASE_SCHEMA

    def save(self, release: Release) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT INTO releases (id, body) VALUES (?, ?)",
                (release.release_id, release.model_dump_json()),
            )

    def activate(self, release_id: str) -> None:
        with self._connect() as db:
            if not db.execute("SELECT 1 FROM releases WHERE id = ?", (release_id,)).fetchone():
                raise ReleaseNotFound(release_id)
            db.execute("INSERT OR REPLACE INTO active_release VALUES (1, ?)", (release_id,))

    def active_id(self) -> str | None:
        with self._connect() as db:
            row = db.execute("SELECT release_id FROM active_release").fetchone()
        return row[0] if row else None

    def get(self, release_id: str) -> Release:
        with self._connect() as db:
            row = db.execute("SELECT body FROM releases WHERE id = ?", (release_id,)).fetchone()
        if not row:
            raise ReleaseNotFound(release_id)
        return Release.model_validate_json(row[0])

    def list_ids(self) -> list[str]:
        with self._connect() as db:
            return [r[0] for r in db.execute("SELECT id FROM releases ORDER BY seq")]
