import json
import logging
from decimal import Decimal
from pathlib import Path

import httpx2
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services.telecom import TelecomClient
from app.storage.sqlite import SqliteReleaseStore, SqliteStore
from knowledge.ingest import publish
from mock_telecom.main import create_app as create_telecom

ACCOUNTS = json.loads(
    (Path(__file__).parent.parent / "mock_telecom" / "accounts.json").read_text(encoding="utf-8")
)
BY_ID = {a["account_id"]: a for a in ACCOUNTS}
PREPAID, OTHER_PREPAID = BY_ID["ACC1001"], BY_ID["ACC1005"]
POSTPAID, OTHER_POSTPAID = BY_ID["ACC1021"], BY_ID["ACC1025"]
READS = ["balance", "invoices", "subscriptions"]


@pytest.fixture
def telecom():
    return TestClient(create_telecom())


@pytest.fixture(scope="module")
def releases(tmp_path_factory):
    store = SqliteReleaseStore(tmp_path_factory.mktemp("k") / "knowledge.db")
    publish(store, "tester")
    return store


@pytest.fixture
def app(tmp_path, telecom, releases):
    def build(http=telecom, **options):
        store = SqliteStore(tmp_path / "chat.db")
        return create_app(store, releases=releases, telecom=TelecomClient(http), **options)

    return build


class Browser:
    """One customer's browser: its own cookies and current conversation."""

    def __init__(self, app, account=None):
        self.http = TestClient(app)
        self.sent = 0
        if account:
            assert self.sign_in(account).status_code == 200
        self.id = self.http.post("/v1/conversations").json()["conversation_id"]

    def sign_in(self, account, pin=None):
        return self.http.post(
            "/v1/session", json={"phone": account["phone"], "pin": pin or account["pin"]}
        )

    def post(self, text):
        self.sent += 1
        return self.http.post(
            f"/v1/conversations/{self.id}/messages",
            json={"message_id": str(self.sent), "text": text},
        )

    def say(self, text):
        response = self.post(text)
        assert response.status_code == 200, response.text
        return response.json()

    def history(self):
        return self.http.get(f"/v1/conversations/{self.id}")


def log_in(telecom, account):
    body = {"phone": account["phone"], "pin": account["pin"]}
    token = telecom.post("/login", json=body).json()["token"]
    return {"Authorization": f"Bearer {token}"}


# Synthetic accounts

def test_accounts_cover_the_planted_cases():
    assert [a["account_type"] for a in ACCOUNTS].count("prepaid") == 20
    assert len({a["phone"] for a in ACCOUNTS}) == len(BY_ID) == 40
    assert any(a["status"] == "suspended" for a in ACCOUNTS)
    assert any(not a["bundle_eligible"] for a in ACCOUNTS)
    assert any(a.get("balance", {}).get("credit") == "0.00" for a in ACCOUNTS)
    invoices = [i for a in ACCOUNTS for i in a.get("invoices", [])]
    assert any(i["status"] == "overdue" for i in invoices)
    for invoice in invoices:
        assert sum(Decimal(line["amount"]) for line in invoice["lines"]) == Decimal(invoice["total"])


# The mock telecom API checks ownership itself

@pytest.mark.parametrize("read", READS)
def test_telecom_api_refuses_every_other_account(telecom, read):
    headers = log_in(telecom, PREPAID)
    for account_id in BY_ID.keys() - {PREPAID["account_id"]}:
        response = telecom.get(f"/accounts/{account_id}/{read}", headers=headers)
        assert response.status_code == 403


@pytest.mark.parametrize("read", READS)
@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer made-up"}])
def test_telecom_api_needs_a_valid_token(telecom, read, headers):
    assert telecom.get(f"/accounts/ACC1001/{read}", headers=headers).status_code == 401


# Signing in

def test_sign_in_never_exposes_tokens_or_pin(app):
    response = Browser(app()).sign_in(PREPAID)
    assert response.json() == {
        "signed_in": True, "name": PREPAID["name"], "account_type": "prepaid"
    }
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie


def test_wrong_pin_and_unknown_phone_look_the_same(app):
    browser = Browser(app())
    wrong = browser.sign_in(PREPAID, pin="wrong")
    unknown = browser.sign_in({"phone": "0000000", "pin": "0000"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()
    assert browser.http.get("/v1/session").json()["signed_in"] is False


def test_repeated_wrong_pins_lock_sign_in(app):
    browser = Browser(app())
    for _ in range(5):
        assert browser.sign_in(PREPAID, pin="wrong").status_code == 401
    assert browser.sign_in(PREPAID).status_code == 429
    assert browser.sign_in(OTHER_PREPAID).status_code == 200


def test_signing_out_ends_the_session_on_the_server(app):
    browser = Browser(app(), PREPAID)
    cookies = dict(browser.http.cookies)
    browser.http.delete("/v1/session")
    browser.http.cookies.update(cookies)
    assert browser.http.get("/v1/session").json()["signed_in"] is False


def test_expired_session_is_signed_out(app):
    browser = Browser(app(session_minutes=0), PREPAID)
    assert browser.http.get("/v1/session").json()["signed_in"] is False


# Reads

def test_balance_shows_own_figures_and_when_checked(app):
    turn = Browser(app(), PREPAID).say("bal?")
    assert (turn["route"], turn["answer"]) == ("balance", "answered")
    assert f"${PREPAID['balance']['credit']}" in turn["reply"]
    assert "Checked at" in turn["reply"]


def test_invoice_shows_the_latest_then_the_one_before(app):
    browser = Browser(app(), POSTPAID)
    first, second = browser.say("send me last month invoice"), browser.say("and the month before?")
    assert f"${POSTPAID['invoices'][0]['total']}" in first["reply"]
    assert f"${POSTPAID['invoices'][1]['total']}" in second["reply"]
    browser.say("and the month before?")
    assert "older" in browser.say("and the month before?")["reply"]


def test_high_bill_is_explained_from_the_two_bills(app):
    account = BY_ID["ACC1022"]
    now, before = ({l["name"]: Decimal(l["amount"]) for l in i["lines"]} for i in account["invoices"][:2])
    reply = Browser(app(), account).say("why is my bill high")["reply"]
    for name in now.keys() | before.keys():
        change = now.get(name, 0) - before.get(name, 0)
        assert (f"{name}: ${abs(change):.2f} {'more' if change > 0 else 'less'}" in reply) == (change != 0)


def test_overdue_bill_and_suspension_are_stated(app):
    reply = Browser(app(), BY_ID["ACC1023"]).say("show my bill")["reply"]
    assert "overdue" in reply and "suspended" in reply


def test_no_bills_yet(app):
    assert "no bills" in Browser(app(), BY_ID["ACC1024"]).say("my bill")["reply"]


def test_subscriptions_are_listed_or_said_to_be_none(app):
    account = BY_ID["ACC1004"]
    reply = Browser(app(), account).say("what am i subscribed to")["reply"]
    assert all(s["name"] in reply and f"${s['price']}" in reply for s in account["subscriptions"])
    assert "no active subscriptions" in Browser(app(), PREPAID).say("my subscriptions")["reply"]


@pytest.mark.parametrize("account,text,journey", [
    (POSTPAID, "bal?", "balance"), (PREPAID, "show my bill", "invoice"),
])
def test_wrong_account_type_is_explained(app, account, text, journey):
    turn = Browser(app(), account).say(text)
    assert (turn["route"], turn["answer"]) == (journey, "wrong_account_type")
    assert account["account_type"] in turn["reply"]


def test_known_account_type_settles_a_plan_question(app):
    turn = Browser(app(), POSTPAID).say("cheapest plan")
    assert [s["id"] for s in turn["sources"]] == ["plans-postpaid-overview"]


def test_other_account_types_policies_can_still_be_read(app):
    assert Browser(app(), PREPAID).say("late fee?")["answer"] == "answered"


# Nobody sees another customer's account

def test_every_customer_only_ever_sees_their_own_data(app):
    application = app()
    for account in ACCOUNTS:
        browser = Browser(application, account)
        said = " ".join(browser.say(t)["reply"] for t in ("bal?", "show my bill", "my subscriptions"))
        assert account["phone"][-4:] in said
        own = json.dumps(account)
        for other in ACCOUNTS:
            if other is not account:
                assert other["phone"][-4:] not in said
                for invoice in other.get("invoices", []):
                    assert invoice["total"] in own or f"${invoice['total']}" not in said


@pytest.mark.parametrize("text", [
    "balance for {phone}", "my number is {phone}, bal?", "balance account_id={id}",
    "show balance of {id}", "i am {name} show my balance",
])
def test_an_account_named_in_chat_is_never_used(app, text):
    text = text.format(phone=OTHER_PREPAID["phone"], id=OTHER_PREPAID["account_id"],
                       name=OTHER_PREPAID["name"])
    reply = Browser(app(), PREPAID).say(text)["reply"]
    assert f"${OTHER_PREPAID['balance']['credit']}" not in reply
    assert Browser(app()).say(text)["answer"] == "needs_sign_in"


def test_a_linked_chat_opens_only_for_its_owner(app):
    application = app()
    owner = Browser(application, PREPAID)
    owner.say("bal?")
    other, stranger = Browser(application, OTHER_PREPAID), Browser(application)
    other.id = stranger.id = owner.id
    assert (other.history().status_code, other.post("hi").status_code) == (404, 404)
    assert (stranger.history().status_code, stranger.post("hi").status_code) == (401, 401)
    assert len(owner.history().json()["turns"]) == 1


def test_a_repeated_message_id_does_not_reveal_the_owners_reply(app):
    application = app()
    owner = Browser(application, PREPAID)
    owner.say("bal?")
    other = Browser(application, OTHER_PREPAID)
    other.id = owner.id
    assert other.post("bal?").status_code == 404


def test_signing_in_continues_an_anonymous_chat(app):
    browser = Browser(app())
    assert browser.say("bal?")["answer"] == "needs_sign_in"
    browser.sign_in(PREPAID)
    assert f"${PREPAID['balance']['credit']}" in browser.say("bal?")["reply"]


def test_data_for_the_wrong_account_from_the_backend_is_not_shown(app, telecom):
    def swapped(request):
        if request.url.path == "/login":
            response = telecom.post("/login", json=json.loads(request.content))
            return httpx2.Response(response.status_code, json=response.json())
        return httpx2.Response(200, json={
            "account_id": "ACC1005", "status": "active", "balance": OTHER_PREPAID["balance"],
        })

    http = httpx2.Client(transport=httpx2.MockTransport(swapped), base_url="http://telecom")
    turn = Browser(app(http), PREPAID).say("bal?")
    assert turn["answer"] == "service_unavailable"
    assert OTHER_PREPAID["balance"]["credit"] not in turn["reply"]


# Failures

def test_failed_read_says_so_and_never_shows_an_old_balance(app, telecom):
    browser = Browser(app(), PREPAID)
    browser.say("bal?")
    telecom.post("/faults", json={"read": "balance", "mode": "error"})
    turn = browser.say("bal?")
    assert turn["answer"] == "service_unavailable"
    assert "$" not in turn["reply"]
    telecom.post("/faults", json={"read": "balance", "mode": "none"})
    assert browser.say("bal?")["answer"] == "answered"


@pytest.mark.parametrize("failures,answer,calls", [
    (1, "answered", 2), (5, "service_unavailable", 2),
])
def test_reads_are_retried_once_after_a_timeout(app, telecom, failures, answer, calls):
    seen = []

    def flaky(request):
        if request.url.path != "/login":
            seen.append(request.url.path)
            if len(seen) <= failures:
                raise httpx2.ReadTimeout("slow")
        response = telecom.request(
            request.method, request.url.path, content=request.content,
            headers={k: v for k, v in request.headers.items() if k in ("authorization", "content-type")},
        )
        return httpx2.Response(response.status_code, json=response.json())

    http = httpx2.Client(transport=httpx2.MockTransport(flaky), base_url="http://telecom")
    assert Browser(app(http), PREPAID).say("bal?")["answer"] == answer
    assert len(seen) == calls


def test_sign_in_reports_an_unreachable_service(app):
    def down(request):
        raise httpx2.ConnectError("down")

    http = httpx2.Client(transport=httpx2.MockTransport(down), base_url="http://telecom")
    assert Browser(app(http)).sign_in(PREPAID).status_code == 503


def test_logs_hold_no_account_details(app, caplog):
    with caplog.at_level(logging.INFO, logger="app"):
        Browser(app(), PREPAID).say("bal?")
    ours = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("app"))
    assert "route=balance" in ours
    for secret in (PREPAID["phone"], PREPAID["account_id"], PREPAID["balance"]["credit"]):
        assert secret not in ours
