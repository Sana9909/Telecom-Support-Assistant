import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import httpx2
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services.actions import ActionService
from app.services.telecom import TelecomClient
from app.storage.sqlite import SqliteStore
from mock_telecom.main import create_app as create_telecom
from tests.test_accounts import BY_ID, Browser, log_in, releases  # noqa: F401

RICH = BY_ID["ACC1001"]          # prepaid, $13.42 credit, no subscriptions
OTHER = BY_ID["ACC1005"]
BROKE = BY_ID["ACC1002"]
SUSPENDED = BY_ID["ACC1003"]
INELIGIBLE = BY_ID["ACC1004"]    # three subscriptions
POSTPAID = BY_ID["ACC1022"]      # one subscription
DONE_WORDS = re.compile(r"\b(done|activated|added|bought|cancelled|completed|success\w*)\b", re.I)


class Shopper(Browser):
    def tap(self, turn, choice="confirm", message_id=None):
        self.sent += 1
        return self.http.post(f"/v1/conversations/{self.id}/selections", json={
            "message_id": message_id or f"tap{self.sent}",
            "token": turn["confirmation"]["token"], "choice": choice,
        })


@pytest.fixture
def telecom():
    return TestClient(create_telecom())


@pytest.fixture
def app(tmp_path, telecom, releases):  # noqa: F811
    def build(http=telecom, **options):
        store = SqliteStore(tmp_path / "chat.db")
        return create_app(store, releases=releases, telecom=TelecomClient(http), **options)

    return build


def fault(telecom, read, mode):
    assert telecom.post("/faults", json={"read": read, "mode": mode}).status_code == 200


def orders(telecom, account):
    return telecom.get(f"/accounts/{account['account_id']}/orders",
                       headers=log_in(telecom, account)).json()["orders"]


def credit(telecom, account):
    url = f"/accounts/{account['account_id']}/balance"
    return telecom.get(url, headers=log_in(telecom, account)).json()["balance"]["credit"]


# Offering

def test_nothing_happens_before_confirmation(app, telecom):
    turn = Shopper(app(), RICH).say("add 5gb")
    assert (turn["route"], turn["answer"]) == ("buy_bundle", "needs_confirmation")
    assert "5GB" in turn["reply"] and "$9.00" in turn["reply"]
    assert not DONE_WORDS.search(turn["reply"])
    assert orders(telecom, RICH) == []


def test_confirming_buys_exactly_once(app, telecom):
    shopper = Shopper(app(), RICH)
    turn = shopper.tap(shopper.say("add 5gb")).json()
    assert turn["answer"] == "completed"
    [order] = orders(telecom, RICH)
    assert order["reference"] in turn["reply"]
    assert credit(telecom, RICH) == "4.42"


def test_typed_yes_confirms_the_only_offer(app, telecom):
    shopper = Shopper(app(), RICH)
    shopper.say("add 5gb")
    assert shopper.say("yes")["answer"] == "completed"
    assert shopper.say("yes")["route"] == "unclear"
    assert len(orders(telecom, RICH)) == 1


@pytest.mark.parametrize("decline", ["tap", "no"])
def test_declining_closes_the_offer(app, telecom, decline):
    shopper = Shopper(app(), RICH)
    offer = shopper.say("add 5gb")
    reply = shopper.tap(offer, "decline").json() if decline == "tap" else shopper.say("no")
    assert reply["answer"] == "closed"
    assert shopper.tap(offer).json()["answer"] == "closed"
    assert orders(telecom, RICH) == []


@pytest.mark.parametrize("account,reason", [
    (BROKE, "credit"), (SUSPENDED, "suspended"), (INELIGIBLE, "can't buy"),
])
def test_ineligible_customers_get_a_reason_and_no_button(app, account, reason):
    turn = Shopper(app(), account).say("add 5gb")
    assert turn["answer"] == "not_eligible"
    assert reason in turn["reply"]
    assert turn["confirmation"] is None


def test_postpaid_cannot_buy_a_bundle(app):
    assert Shopper(app(), POSTPAID).say("add 5gb")["answer"] == "wrong_account_type"


@pytest.mark.parametrize("text", ["i need more data", "add 7gb"])
def test_missing_or_unknown_size_lists_the_choices(app, text):
    shopper = Shopper(app(), RICH)
    turn = shopper.say(text)
    assert turn["answer"] == "needs_choice"
    assert len(turn["buttons"]) == 4
    assert shopper.say(turn["buttons"][1])["answer"] == "needs_confirmation"


def test_yes_please_counts_as_yes(app):
    shopper = Shopper(app(), RICH)
    shopper.say("add 5gb")
    assert shopper.say("yes please")["answer"] == "completed"


def test_unclear_message_repeats_the_question_before_any_yes(app, telecom):
    shopper = Shopper(app(), RICH)
    shopper.say("add 5gb")
    turn = shopper.say("hi")
    assert "5GB" in turn["reply"] and turn["buttons"] == ["Yes", "No"]
    assert orders(telecom, RICH) == []
    assert shopper.say("yes")["answer"] == "completed"


# Cancelling

def test_named_subscription_is_cancelled_after_confirming(app, telecom):
    shopper = Shopper(app(), INELIGIBLE)
    names = [s["name"] for s in INELIGIBLE["subscriptions"]]
    offer = shopper.say(f"cancel {names[1].lower()} subscription")
    assert names[1] in offer["reply"]
    assert shopper.tap(offer).json()["answer"] == "completed"
    left = shopper.say("my subscriptions")["reply"]
    assert names[1] not in left and names[0] in left


def test_subscription_can_be_chosen_by_position(app):
    shopper = Shopper(app(), INELIGIBLE)
    shopper.say("what am i subscribed to")
    assert INELIGIBLE["subscriptions"][1]["name"] in shopper.say("cancel the second one")["reply"]


def test_unclear_subscription_is_asked_about(app):
    shopper = Shopper(app(), INELIGIBLE)
    turn = shopper.say("cancel a subscription")
    assert turn["answer"] == "needs_choice"
    assert len(turn["buttons"]) == 3
    assert shopper.say(turn["buttons"][2])["answer"] == "needs_confirmation"


def test_nothing_to_cancel(app):
    assert "no active subscriptions" in Shopper(app(), RICH).say("unsubscribe")["reply"]


# Repeated, expired and swapped taps

def test_repeated_taps_return_the_status_without_buying_again(app, telecom):
    shopper = Shopper(app(), RICH)
    offer = shopper.say("add 2gb")
    replies = [shopper.tap(offer).json() for _ in range(3)]
    assert {r["answer"] for r in replies} == {"completed"}
    assert len(orders(telecom, RICH)) == 1


def test_resent_tap_with_the_same_message_id_returns_the_same_turn(app, telecom):
    shopper = Shopper(app(), RICH)
    offer = shopper.say("add 2gb")
    assert shopper.tap(offer, message_id="x").json() == shopper.tap(offer, message_id="x").json()
    assert len(orders(telecom, RICH)) == 1


def test_simultaneous_taps_buy_once(app, telecom):
    shopper = Shopper(app(), RICH)
    offer = shopper.say("add 2gb")
    with ThreadPoolExecutor(8) as pool:
        replies = list(pool.map(lambda n: shopper.tap(offer, message_id=f"t{n}"), range(8)))
    assert all(r.status_code == 200 for r in replies)
    assert len(orders(telecom, RICH)) == 1


def test_simultaneous_taps_on_two_servers_buy_once(app, telecom):
    """Separate apps share only the database, so no in-process lock can help."""
    first = Shopper(app(), RICH)
    offer = first.say("add 2gb")
    servers = [app() for _ in range(6)]

    def tap(n):
        client = TestClient(servers[n], cookies=dict(first.http.cookies))
        return client.post(f"/v1/conversations/{first.id}/selections", json={
            "message_id": f"s{n}", "token": offer["confirmation"]["token"], "choice": "confirm",
        }).status_code

    with ThreadPoolExecutor(6) as pool:
        assert set(pool.map(tap, range(6))) == {200}
    assert len(orders(telecom, RICH)) == 1


def test_expired_offer_cannot_be_confirmed(app, telecom):
    shopper = Shopper(app(confirm_minutes=0), RICH)
    offer = shopper.say("add 5gb")
    turn = shopper.tap(offer).json()
    assert turn["answer"] == "closed" and "expired" in turn["reply"]
    assert shopper.say("yes")["route"] == "unclear"
    assert orders(telecom, RICH) == []


def test_another_customers_button_does_nothing(app, telecom):
    application = app()
    offer = Shopper(application, RICH).say("add 5gb")
    thief = Shopper(application, OTHER)
    turn = thief.tap(offer).json()
    assert turn["answer"] == "invalid_confirmation"
    assert "5GB" not in turn["reply"]
    assert orders(telecom, RICH) == orders(telecom, OTHER) == []


def test_a_button_from_another_chat_does_nothing(app, telecom):
    application = app()
    first, second = Shopper(application, RICH), Shopper(application, RICH)
    assert second.tap(first.say("add 5gb")).json()["answer"] == "invalid_confirmation"
    assert orders(telecom, RICH) == []


def test_made_up_token_and_signed_out_tap_do_nothing(app, telecom):
    shopper = Shopper(app(), RICH)
    offer = shopper.say("add 5gb")
    fake = {"confirmation": {"token": "made-up"}}
    assert shopper.tap(fake).json()["answer"] == "invalid_confirmation"
    shopper.http.delete("/v1/session")
    assert shopper.tap(offer).status_code == 401
    assert orders(telecom, RICH) == []


@pytest.mark.parametrize("next_message", ["make it 2gb", "bal?", "whats the late fee"])
def test_moving_on_cancels_the_waiting_offer(app, telecom, next_message):
    shopper = Shopper(app(), RICH)
    offer = shopper.say("add 5gb")
    shopper.say(next_message)
    assert shopper.tap(offer).json()["answer"] == "closed"
    assert orders(telecom, RICH) == []


def test_token_is_not_stored_or_shown_again(app, tmp_path):
    shopper = Shopper(app(), RICH)
    token = shopper.say("add 5gb")["confirmation"]["token"]
    assert shopper.history().json()["turns"][0]["confirmation"] is None
    assert token.encode() not in b"".join(p.read_bytes() for p in tmp_path.glob("chat.db*"))


# Changes between offer and confirmation

def test_changed_price_makes_a_new_offer(app, telecom):
    shopper = Shopper(app(), RICH)
    offer = shopper.say("add 5gb")
    telecom.post("/prices", json={"bundle": "5gb", "price": "10.00"})
    second = shopper.tap(offer).json()
    assert second["answer"] == "needs_confirmation"
    assert "$10.00" in second["reply"]
    assert orders(telecom, RICH) == []
    assert shopper.tap(second).json()["answer"] == "completed"
    assert credit(telecom, RICH) == "3.42"


def test_lost_eligibility_stops_the_purchase(app, telecom):
    application = app()
    a, b = Shopper(application, RICH), Shopper(application, RICH)
    first, second = a.say("add 5gb"), b.say("add 5gb")
    assert a.tap(first).json()["answer"] == "completed"
    turn = b.tap(second).json()
    assert turn["answer"] == "failed" and "credit" in turn["reply"]
    assert len(orders(telecom, RICH)) == 1


def test_the_telecom_api_rejects_a_stale_price_itself(telecom):
    response = telecom.post("/accounts/ACC1001/orders", headers={
        **log_in(telecom, RICH), "Idempotency-Key": "k",
    }, json={"kind": "buy_bundle", "item": "5gb", "price": "1.00"})
    assert (response.status_code, response.json()["detail"]) == (409, "price_changed")


@pytest.mark.parametrize("method,path", [("post", "orders"), ("get", "orders/k"), ("get", "offers")])
def test_telecom_orders_are_limited_to_the_owner(telecom, method, path):
    headers = {**log_in(telecom, OTHER), "Idempotency-Key": "k"}
    body = {"json": {"kind": "buy_bundle", "item": "5gb", "price": "9.00"}} if method == "post" else {}
    assert getattr(telecom, method)(f"/accounts/ACC1001/{path}", headers=headers, **body).status_code == 403


# Unknown outcomes

def test_lost_reply_is_settled_by_a_lookup_not_a_resend(app, telecom):
    fault(telecom, "orders", "lost")
    shopper = Shopper(app(), RICH)
    assert shopper.tap(shopper.say("add 5gb")).json()["answer"] == "completed"
    assert len(orders(telecom, RICH)) == 1


def test_unknown_outcome_is_admitted_then_settled(app, telecom):
    fault(telecom, "orders", "lost")
    fault(telecom, "order_status", "error")
    shopper = Shopper(app(), RICH)
    offer = shopper.say("add 5gb")
    turn = shopper.tap(offer).json()
    assert turn["answer"] == "unknown"
    assert not DONE_WORDS.search(turn["reply"])
    # Asking again must not buy a second bundle while the first is unsettled.
    assert shopper.say("add 5gb")["answer"] == "unknown"
    assert shopper.tap(offer).json()["answer"] == "unknown"
    fault(telecom, "order_status", "none")
    assert shopper.say("Check the status")["answer"] == "completed"
    assert len(orders(telecom, RICH)) == 1


def test_status_endpoint_is_true_and_private(app, telecom):
    application = app()
    fault(telecom, "orders", "lost")
    fault(telecom, "order_status", "error")
    shopper = Shopper(application, RICH)
    offer = shopper.say("add 5gb")
    url = f"/v1/actions/{offer['confirmation']['action_id']}"
    assert shopper.http.get(url).json()["status"] == "offered"
    shopper.tap(offer)
    assert shopper.http.get(url).json()["status"] == "unknown"
    fault(telecom, "order_status", "none")
    assert shopper.http.get(url).json()["status"] == "completed"
    assert Shopper(application, OTHER).http.get(url).status_code == 404
    assert Shopper(application).http.get(url).status_code == 401


@pytest.fixture
def service(tmp_path):
    """An action service with a clock and a telecom API the test controls."""
    class Clock:
        time = datetime(2027, 1, 1, tzinfo=timezone.utc)

        def __call__(self):
            return self.time

    def build(handler):
        store, clock = SqliteStore(tmp_path / "a.db"), Clock()
        http = httpx2.Client(transport=httpx2.MockTransport(handler), base_url="http://t")
        client = TelecomClient(http)
        customer = client.sign_in("1", "1")
        chat = store.create_conversation()
        return ActionService(store, client, clock), clock, customer, chat

    return build


def fake_telecom(on_order, on_lookup):
    def handler(request):
        path = request.url.path
        if path == "/login":
            return httpx2.Response(200, json={
                "token": "t", "account_id": "A", "account_type": "prepaid", "name": "A", "phone": "1234",
            })
        if path.endswith("/offers"):
            return httpx2.Response(200, json={"account_id": "A", "status": "active", "offers": [
                {"bundle": "5gb", "price": "9.00", "eligible": True, "reason": None}]})
        return on_order() if request.method == "POST" else on_lookup()

    return handler


def slow():
    raise httpx2.ReadTimeout("slow")


def test_missing_order_stays_unknown_until_it_can_no_longer_arrive(service):
    sent = []

    def order():
        sent.append(1)
        slow()

    actions, clock, customer, chat = service(
        fake_telecom(order, lambda: httpx2.Response(404, json={"detail": "unknown"})))
    offer = actions.offer_bundle(customer, chat, "5gb")
    assert actions.confirm(offer.token, customer, chat).status == "unknown"
    clock.time += timedelta(seconds=30)
    assert actions.status(offer.action.id, customer).status == "unknown"
    clock.time += timedelta(minutes=5)
    assert actions.status(offer.action.id, customer).status == "failed"
    assert len(sent) == 1


def test_an_order_that_never_left_is_a_clear_failure(service):
    def refuse():
        raise httpx2.ConnectError("down")

    actions, _, customer, chat = service(fake_telecom(refuse, slow))
    offer = actions.offer_bundle(customer, chat, "5gb")
    assert actions.confirm(offer.token, customer, chat).status == "failed"


def test_simultaneous_confirmations_send_one_order(service):
    """Counts orders sent, since the telecom API would hide a repeated one."""
    sent = []

    def order():
        sent.append(1)
        time.sleep(0.05)
        return httpx2.Response(200, json={"account_id": "A", "reference": "R1"})

    actions, _, customer, chat = service(
        fake_telecom(order, lambda: httpx2.Response(404, json={"detail": "unknown"})))
    for _ in range(5):
        sent.clear()
        offer = actions.offer_bundle(customer, chat, "5gb")
        together = threading.Barrier(8)

        def confirm(_, offer=offer, together=together):
            together.wait()
            return actions.confirm(offer.token, customer, chat).status

        with ThreadPoolExecutor(8) as pool:
            assert "completed" in set(pool.map(confirm, range(8)))
        assert len(sent) == 1


def test_a_crash_after_sending_is_picked_up_by_the_status_check(service):
    def crash():
        raise SystemExit

    found = {"account_id": "A", "reference": "R1", "kind": "buy_bundle", "item": "5gb", "price": "9.00"}
    actions, clock, customer, chat = service(
        fake_telecom(crash, lambda: httpx2.Response(200, json=found)))
    offer = actions.offer_bundle(customer, chat, "5gb")
    with pytest.raises(SystemExit):
        actions.confirm(offer.token, customer, chat)
    clock.time += timedelta(minutes=2)
    assert actions.status(offer.action.id, customer).status == "completed"


# Wording

def test_only_completed_actions_use_completion_words(app, telecom):
    application = app()
    replies = []
    for mode in ("none", "error", "lost"):
        for account in (RICH, OTHER, BROKE):
            fault(telecom, "orders", mode)
            fault(telecom, "order_status", "error" if mode == "lost" else "none")
            shopper = Shopper(application, account)
            offer = shopper.say("add 2gb")
            replies.append(offer)
            if offer["confirmation"]:
                replies += [shopper.tap(offer).json(), shopper.say("status")]
    assert {"completed", "unknown", "not_eligible"} <= {r["answer"] for r in replies}
    for reply in replies:
        assert bool(DONE_WORDS.search(reply["reply"])) == (reply["answer"] == "completed"), reply
