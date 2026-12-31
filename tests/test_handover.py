"""Handover to a person, and the messaging channel."""

import json
import logging
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services.messaging import MessagingClient
from app.services.telecom import TelecomClient
from app.storage.sqlite import SqliteStore
from mock_messaging.main import create_app as create_provider, signature
from mock_telecom.main import create_app as create_telecom
from tests.test_accounts import BY_ID, Browser, log_in, releases  # noqa: F401

RICH, OTHER, POSTPAID = BY_ID["ACC1001"], BY_ID["ACC1005"], BY_ID["ACC1021"]
SUBSCRIBER = BY_ID["ACC1004"]
SECRET, AGENT = "test-secret", "test-agent"
MONDAY = datetime(2027, 1, 4, 10, 0, tzinfo=timezone.utc)
BACK = "Back to the assistant"


class Clock:
    now = MONDAY

    def __call__(self):
        return self.now


class World:
    """The assistant with every service it talks to."""

    def __init__(self, tmp_path, releases):
        self.clock = Clock()
        self.telecom = TestClient(create_telecom())
        self.provider_app = create_provider(SECRET, TestClient(create_telecom()), self.telecom)
        self.provider = TestClient(self.provider_app)
        self.path = tmp_path / "chat.db"
        self.app = self.build(releases)
        self.provider_app.state.assistant = TestClient(self.app)
        self.desk = TestClient(self.app, headers={"Authorization": f"Bearer {AGENT}"})

    def build(self, releases):
        return create_app(
            SqliteStore(self.path), releases=releases, telecom=TelecomClient(self.telecom),
            agent_token=AGENT, messaging_secret=SECRET,
            messaging=MessagingClient(self.provider, SECRET), clock=self.clock,
        )

    def web(self, account=None):
        return Web(self.app, account)

    def phone(self, account=None):
        return Phone(self, account)

    def check_in(self):
        response = self.desk.post("/v1/desk/checkin")
        assert response.status_code == 200, response.text
        return response.json()["handovers"]

    def act(self, handover, what, **body):
        return self.desk.post(f"/v1/desk/handovers/{handover['id']}/{what}", json=body)

    def orders(self, account):
        return self.telecom.get(f"/accounts/{account['account_id']}/orders",
                                headers=log_in(self.telecom, account)).json()["orders"]


class Web(Browser):
    """Talks through the web chat. `talk` returns what the customer sees."""

    def talk(self, text):
        self.last = self.say(text)
        return self.last["reply"]

    def confirm(self):
        self.sent += 1
        self.last = self.http.post(f"/v1/conversations/{self.id}/selections", json={
            "message_id": str(self.sent), "choice": "confirm",
            "token": self.last["confirmation"]["token"],
        }).json()
        return self.last["reply"]

    def updates(self, after=0):
        return self.http.get(f"/v1/conversations/{self.id}/updates", params={"after": after})

    def from_desk(self):
        return [m["text"] for m in self.updates().json()["messages"]]


class Phone:
    """Talks through the messaging channel."""

    def __init__(self, world, account=None):
        self.world, self.number = world, (account or {"phone": "5559999"})["phone"]
        if account:
            self.talk("bal?")
            self.talk(self.code())

    def inbox(self):
        return self.world.provider.get(f"/inbox/{self.number}").json()

    def code(self):
        return self.inbox()["sms"][-1]["code"]

    def send(self, **typed):
        return self.world.provider.post("/type", json={"phone": self.number, **typed}).json()["status"]

    def _new(self, **typed):
        before = len(self.inbox()["messages"])
        assert self.send(**typed) == 200
        self.new = self.inbox()["messages"][before:]
        return "\n".join(m["text"] for m in self.new)

    def talk(self, text):
        return self._new(text=text)

    def payload(self, label):
        return next(b["payload"] for b in self.new[-1]["buttons"] if b["label"] == label)

    def confirm(self):
        return self._new(payload=self.payload("Confirm"))

    def from_desk(self):
        return [m["text"] for m in self.inbox()["messages"]]


@pytest.fixture
def world(tmp_path, releases):  # noqa: F811
    world = World(tmp_path, releases)
    return world


@pytest.fixture(params=["web", "phone"])
def customer(request, world):
    """Opens a customer in each channel."""
    return getattr(world, request.param)


# The same journeys in both channels

@pytest.mark.parametrize("account,messages", [
    (None, ["wats in the 10gb plan", "net not working", "iphone 15"]),
    (None, ["can i get refund"]),
    (RICH, ["bal?", "what about roaming"]),
    (POSTPAID, ["why is my bill high", "what am i subscribed to"]),
    (RICH, ["add 7gb", "Buy 2GB for $5.00", "no"]),
    (RICH, ["i want to talk to someone", "no"]),
])
def test_same_journey_gives_the_same_replies(world, account, messages):
    world.check_in()
    web, phone = world.web(account), world.phone(account)
    if account:
        web.talk("bal?")  # as the phone customer did to sign in
    for text in messages:
        assert web.talk(text) == phone.talk(text) != ""


def test_buying_works_in_both_channels(world, customer):
    shopper = customer(RICH)
    assert "$5.00" in shopper.talk("add 2gb")
    assert shopper.confirm().startswith("Done.")
    assert len(world.orders(RICH)) == 1


def test_cancelling_works_in_both_channels(customer):
    chat = customer(SUBSCRIBER)
    chat.talk("cancel a subscription")
    chat.talk(f"Cancel {SUBSCRIBER['subscriptions'][0]['name']}")
    assert "cancelled" in chat.confirm()


def test_handover_works_in_both_channels(world, customer):
    world.check_in()
    chat = customer(RICH)
    chat.talk("my mobile data is not working on iphone 15")
    offer = chat.talk("agent pls")
    assert "mobile data is not working" in offer and "yes or no" in offer
    assert world.check_in() == []

    assert "queue" in chat.talk("yes")
    [item] = world.check_in()
    assert (item["status"], item["name"], item["account_id"]) == ("waiting", RICH["name"], "ACC1001")
    assert item["summary"]["issue"] == "my mobile data is not working on iphone 15"
    assert item["summary"]["journey"] == "troubleshooting"
    assert item["summary"]["steps_given"] and len(item["summary"]["trace_id"]) == 32

    assert world.act(item, "accept", agent="Sam").status_code == 200
    # The assistant stays quiet: "bal?" goes to the agent, not to a balance read.
    assert chat.talk("bal?") == ""
    assert world.act(item, "messages", message_id="m1", text="Hi, Sam here").json()["delivered"]
    assert "Hi, Sam here" in chat.from_desk()[-1]
    [item] = world.check_in()
    assert [m["text"] for m in item["messages"] if m["author"] == "customer"] == ["bal?"]

    assert world.act(item, "end").status_code == 200
    assert "ended" in chat.from_desk()[-1]
    assert "13.42" in chat.talk("bal?")
    assert world.check_in() == []


# Consent and availability

def test_nothing_is_shared_without_consent(world):
    world.check_in()
    chat = world.web(RICH)
    chat.talk("bal?")
    chat.talk("agent")
    assert chat.say("no")["answer"] == "closed"
    assert world.check_in() == []
    assert chat.say("yes")["route"] == "unclear"


def test_moving_on_withdraws_the_offer(world):
    world.check_in()
    chat = world.web(RICH)
    chat.talk("agent")
    chat.talk("bal?")
    assert chat.say("yes")["route"] == "unclear"
    assert world.check_in() == []


def test_yes_answers_only_the_latest_question(world):
    world.check_in()
    chat = world.web(RICH)
    chat.talk("agent")
    chat.talk("add 2gb")
    assert chat.say("yes")["answer"] == "completed"
    assert world.check_in() == []
    chat.talk("add 1gb")
    chat.talk("agent")
    assert chat.say("yes")["answer"] == "handover_waiting"
    assert len(world.orders(RICH)) == 1


def test_unclear_message_repeats_the_consent_question(world):
    world.check_in()
    chat = world.web(RICH)
    chat.talk("agent")
    turn = chat.say("hi")
    assert "share" in turn["reply"] and turn["buttons"] == ["Yes", "No"]


def test_what_is_shared_matches_what_was_shown(world):
    world.check_in()
    chat = world.web(RICH)
    chat.talk("add 2gb")
    chat.confirm()
    shown = chat.talk("agent")
    chat.talk("yes")
    [item] = world.check_in()
    for part in [item["summary"]["issue"], *item["summary"]["requests"], item["account_id"]]:
        assert part in shown
    assert "completed" in item["summary"]["requests"][0]
    assert "phone" not in json.dumps(item) and RICH["phone"] not in json.dumps(item)


@pytest.mark.parametrize("now,opens", [
    (MONDAY.replace(hour=7), "today at 8:00"),
    (MONDAY.replace(hour=20), "tomorrow at 8:00"),
    (MONDAY + timedelta(days=5, hours=10), "Monday at 8:00"),
    (MONDAY + timedelta(days=6), "tomorrow at 8:00"),
])
def test_outside_hours_offers_a_callback(world, now, opens):
    world.clock.now = now
    world.check_in()
    chat = world.web(RICH)
    offer = chat.talk("agent")
    assert opens in offer and "call" in offer
    assert RICH["phone"][-4:] in offer and RICH["phone"] not in offer
    assert chat.say("yes")["answer"] == "callback_requested"
    [item] = world.check_in()
    assert (item["kind"], item["status"], item["phone"]) == ("callback", "requested", RICH["phone"])
    # The assistant carries on, and a second request is not added.
    assert "13.42" in chat.talk("bal?")
    assert "already" in chat.talk("agent")
    assert world.act(item, "end").status_code == 200
    assert world.check_in() == []


def test_callback_needs_sign_in(world):
    world.clock.now = MONDAY.replace(hour=22)
    assert world.web().say("agent")["answer"] == "needs_sign_in"


@pytest.mark.parametrize("why", ["nobody checked in", "desk went quiet", "queue full"])
def test_no_free_agent_offers_a_callback(world, why):
    if why != "nobody checked in":
        world.check_in()
    if why == "desk went quiet":
        world.clock.now += timedelta(minutes=5)
    if why == "queue full":
        for _ in range(5):
            chat = world.web()
            chat.talk("agent")
            chat.talk("yes")
    offer = world.web(RICH).talk("agent")
    assert "Nobody is free" in offer and "call" in offer


def test_availability_is_checked_again_after_consent(world):
    world.check_in()
    chat = world.web(RICH)
    chat.talk("agent")
    world.clock.now += timedelta(minutes=3)
    turn = chat.say("yes")
    assert turn["answer"] == "needs_consent" and "call" in turn["reply"]
    assert world.check_in() == []


def test_old_consent_question_expires(world):
    world.check_in()
    chat = world.web(RICH)
    chat.talk("agent")
    world.clock.now += timedelta(minutes=6)
    world.check_in()
    assert chat.say("yes")["route"] == "unclear"


def test_support_hours_match_the_published_document(world):
    from app.services.handover import CLOSES, OPEN_DAYS, OPENS
    from knowledge.ingest import __file__ as ingest
    from pathlib import Path

    text = (Path(ingest).parent / "documents" / "faq-support-hours.md").read_text(encoding="utf-8")
    assert f"{OPENS}:00 to {CLOSES}:00, Monday to Saturday" in text
    assert OPEN_DAYS == {0, 1, 2, 3, 4, 5}


# While a person has the chat

def connect(world, chat, agent="Sam"):
    world.check_in()
    chat.talk("agent")
    chat.talk("yes")
    item = world.check_in()[-1]
    assert world.act(item, "accept", agent=agent).status_code == 200
    return item


def test_customer_can_return_to_the_assistant(world, customer):
    chat = customer(RICH)
    connect(world, chat)
    assert chat.talk(BACK) != ""
    assert world.check_in() == []
    assert "13.42" in chat.talk("bal?")


def test_waiting_customer_is_told_and_message_is_passed_on(world):
    world.check_in()
    chat = world.web()
    chat.talk("agent")
    chat.talk("yes")
    turn = chat.say("hello?")
    assert "number 1" in turn["reply"] and turn["buttons"] == [BACK]
    assert [m["text"] for m in world.check_in()[0]["messages"]] == ["hello?"]


def test_only_one_agent_can_take_a_chat(world):
    chat = world.web()
    world.check_in()
    chat.talk("agent")
    chat.talk("yes")
    [item] = world.check_in()
    with ThreadPoolExecutor(6) as pool:
        codes = list(pool.map(lambda n: world.act(item, "accept", agent=f"A{n}").status_code, range(6)))
    assert sorted(codes) == [200, 409, 409, 409, 409, 409]


def test_agent_cannot_write_before_accepting_or_after_the_end(world):
    chat = world.web()
    world.check_in()
    chat.talk("agent")
    chat.talk("yes")
    [item] = world.check_in()
    assert world.act(item, "messages", message_id="1", text="x").status_code == 409
    world.act(item, "accept", agent="Sam")
    world.act(item, "end")
    assert world.act(item, "messages", message_id="2", text="x").status_code == 409
    assert "x" not in chat.from_desk()


def test_resent_messages_appear_once(world):
    chat = world.web()
    item = connect(world, chat)
    for _ in range(2):
        world.act(item, "messages", message_id="same", text="Hello")
        chat.http.post(f"/v1/conversations/{chat.id}/messages", json={"message_id": "c", "text": "Hey"})
    assert chat.from_desk().count("Hello") == 1
    assert [m["text"] for m in world.check_in()[0]["messages"]].count("Hey") == 1


def test_desk_is_closed_to_everyone_else(world, tmp_path, releases):  # noqa: F811
    for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "Bearer "}):
        assert TestClient(world.app).post("/v1/desk/checkin", headers=headers).status_code == 403
    unset = TestClient(create_app(SqliteStore(tmp_path / "b.db"), releases=releases,
                                  telecom=TelecomClient(world.telecom)))
    assert unset.post("/v1/desk/checkin", headers={"Authorization": "Bearer None"}).status_code == 403


def test_agent_messages_are_private_to_the_customer(world):
    chat = world.web(RICH)
    connect(world, chat)
    other = world.web(OTHER)
    other.id = chat.id
    assert other.updates().status_code == 404
    assert Web.updates(type("T", (), {"http": TestClient(world.app), "id": chat.id})).status_code == 401


# The messaging channel

def post_event(world, event, secret=SECRET, age=0):
    body = json.dumps(event).encode()
    stamp = str(int(time.time()) - age)
    return TestClient(world.app).post("/v1/channels/messaging/webhook", content=body, headers={
        "X-Timestamp": stamp, "X-Signature": signature(secret, stamp, body)})


def event(text="hours?", **changes):
    return {"event_id": uuid.uuid4().hex, "from": "5559999", "type": "text", "text": text, **changes}


def test_webhook_refuses_unsigned_old_and_malformed_events(world):
    assert post_event(world, event(), secret="wrong").status_code == 403
    assert post_event(world, event(), age=600).status_code == 403
    assert TestClient(world.app).post("/v1/channels/messaging/webhook", json=event()).status_code == 403
    assert post_event(world, {"hello": 1}).status_code == 422
    assert world.phone().inbox()["messages"] == []


def test_webhook_is_closed_without_a_secret(tmp_path, world, releases):  # noqa: F811
    world.app = create_app(SqliteStore(tmp_path / "b.db"), releases=releases,
                           telecom=TelecomClient(world.telecom))
    assert post_event(world, event(), secret="").status_code == 403


def test_code_comes_before_account_data(world):
    phone = world.phone()
    phone.number = RICH["phone"]
    first = phone.talk("bal?")
    assert "code" in first and "13.42" not in first
    wrong = "000000" if phone.code() != "000000" else "111111"
    assert "13.42" not in phone.talk(wrong)
    assert "13.42" in phone.talk(phone.code())
    # Codes are never kept.
    assert phone.code().encode() not in b"".join(p.read_bytes() for p in world.path.parent.glob("chat.db*"))


def test_code_works_once_and_not_for_another_number(world):
    first, second = world.phone(), world.phone()
    first.number, second.number = RICH["phone"], OTHER["phone"]
    first.talk("bal?"), second.talk("bal?")
    if first.code() != second.code():
        assert "13.42" not in second.talk(first.code())
    code = first.code()
    assert "13.42" in first.talk(code)
    body = {"phone": RICH["phone"], "code": code}
    assert world.telecom.post("/login/code", json=body).status_code == 401


def test_guessing_codes_is_locked(world):
    world.telecom.post("/codes", json={"phone": RICH["phone"]})
    code = world.telecom.get(f"/sms/{RICH['phone']}").json()["messages"][-1]["code"]
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(5):
        assert world.telecom.post("/login/code", json={"phone": RICH["phone"], "code": wrong}).status_code == 401
    assert world.telecom.post("/login/code", json={"phone": RICH["phone"], "code": code}).status_code == 429


def test_unknown_number_is_not_revealed(world):
    phone = world.phone()
    assert "code" in phone.talk("bal?")
    assert phone.inbox()["sms"] == []


def test_failed_code_request_is_admitted(world):
    world.telecom.post("/faults", json={"read": "codes", "mode": "error"})
    phone = world.phone()
    assert "can't check" in phone.talk("bal?")


def test_repeated_events_are_answered_once(world):
    phone = world.phone(RICH)
    phone.talk("add 2gb")
    tap = {"payload": phone.payload("Confirm")}
    for _ in range(3):
        assert phone.send(event_id="same", **tap) == 200
    assert sum("Done." in m["text"] for m in phone.inbox()["messages"]) == 1
    phone.send(event_id="other", **tap)
    assert len(world.orders(RICH)) == 1


def test_repeated_code_event_is_harmless(world):
    phone = world.phone()
    phone.number = RICH["phone"]
    phone.talk("bal?")
    code = phone.code()
    for _ in range(2):
        assert phone.send(text=code, event_id="code") == 200
    assert sum("13.42" in t for t in phone.from_desk()) == 1


def test_simultaneous_repeats_are_answered_once(world):
    phone = world.phone(RICH)
    phone.talk("add 2gb")
    tap = {"payload": phone.payload("Confirm")}
    before = len(phone.inbox()["messages"])
    with ThreadPoolExecutor(5) as pool:
        assert set(pool.map(lambda _: phone.send(event_id="same", **tap), range(5))) == {200}
    assert len(phone.inbox()["messages"]) == before + 1
    assert len(world.orders(RICH)) == 1


def test_failed_delivery_is_resent_without_repeating_the_action(world):
    phone = world.phone(RICH)
    phone.talk("add 2gb")
    tap = {"payload": phone.payload("Confirm"), "event_id": "e1"}
    world.provider.post("/faults", json={"mode": "error"})
    assert phone.send(**tap) == 503
    world.provider.post("/faults", json={"mode": "none"})
    assert phone.send(**tap) == 200
    assert phone.inbox()["messages"][-1]["text"].startswith("Done.")
    assert len(world.orders(RICH)) == 1


def test_undelivered_agent_message_can_be_resent(world):
    phone = world.phone(RICH)
    item = connect(world, phone)
    world.provider.post("/faults", json={"mode": "error"})
    assert world.act(item, "messages", message_id="1", text="Hello").json() == {"delivered": False}
    world.provider.post("/faults", json={"mode": "none"})
    assert world.act(item, "messages", message_id="1", text="Hello").json() == {"delivered": True}
    assert sum("Hello" in t for t in phone.from_desk()) == 1


def test_old_yes_button_cannot_answer_a_newer_question(world):
    world.check_in()
    phone = world.phone(RICH)
    phone.talk("agent")
    old = phone.payload("Yes")
    phone.talk("add 2gb")
    assert "out of date" in phone._new(payload=old)
    assert world.orders(RICH) == []


def test_another_customers_button_does_nothing(world):
    phone, thief = world.phone(RICH), world.phone(OTHER)
    phone.talk("add 2gb")
    assert "Nothing was changed" in thief._new(payload=phone.payload("Confirm"))
    assert world.orders(RICH) == world.orders(OTHER) == []


def test_confirmation_token_is_not_stored(world):
    phone = world.phone(RICH)
    phone.talk("add 2gb")
    token = phone.payload("Confirm").split(":", 1)[1]
    assert token.encode() not in b"".join(p.read_bytes() for p in world.path.parent.glob("chat.db*"))


def test_ended_sign_in_asks_for_a_new_code(world):
    phone = world.phone(RICH)
    phone.talk("add 2gb")
    tap = phone.payload("Confirm")
    import sqlite3
    db = sqlite3.connect(world.path)
    db.execute("DELETE FROM sessions")
    db.commit(), db.close()
    assert "code" in phone.talk("bal?")
    assert "13.42" in phone.talk(phone.code())
    assert tap


def test_other_message_types_and_long_text_get_an_answer(world):
    phone = world.phone()
    assert post_event(world, event(type="image", text=None)).status_code == 200
    assert "text" in phone.inbox()["messages"][-1]["text"]
    assert post_event(world, event("x" * 2001)).status_code == 200
    assert "too long" in phone.inbox()["messages"][-1]["text"]


def test_logs_hold_no_phone_numbers_or_words(world, caplog):
    caplog.set_level(logging.INFO)
    phone = world.phone(RICH)
    item = connect(world, phone)
    world.act(item, "messages", message_id="1", text="Confidential words")
    app_logs = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("app"))
    assert app_logs and RICH["phone"] not in app_logs and "Confidential" not in app_logs
