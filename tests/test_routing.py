from datetime import date

import pytest

from app.engine.assistant import Assistant
from app.services.knowledge import KnowledgeService
from app.storage.base import Topic
from app.storage.sqlite import SqliteReleaseStore
from knowledge.ingest import publish


@pytest.fixture(scope="module")
def knowledge(tmp_path_factory):
    releases = SqliteReleaseStore(tmp_path_factory.mktemp("k") / "knowledge.db")
    publish(releases, "tester")
    return KnowledgeService(releases, today=lambda: date(2026, 12, 30))


@pytest.fixture
def chat(knowledge):
    """Send messages in one conversation and return every reply."""
    assistant = Assistant(knowledge)

    def _chat(*messages):
        topic, replies = Topic(), []
        for message in messages:
            replies.append(assistant(message, topic))
            topic = replies[-1].topic
        return replies

    return _chat


def ids(reply):
    return [s.id for s in reply.sources]


READS = {
    "balance": "bal?", "invoice": "why is my bill high",
    "subscriptions": "what am i subscribed to",
}
NOT_BUILT = {
    "buy_bundle": "add 5gb",
    "cancel_subscription": "stop the music thing", "handover": "agent pls",
}


@pytest.mark.parametrize("journey,text", NOT_BUILT.items())
def test_unbuilt_journeys_are_recognised_but_never_claimed(chat, journey, text):
    [reply] = chat(text)
    assert reply.route == journey
    assert "can't" in reply.text
    assert not {"done", "activated", "completed", "successfully"} & set(reply.text.lower().split())


@pytest.mark.parametrize("journey,text", READS.items())
def test_account_reads_ask_for_sign_in_first(chat, journey, text):
    [reply] = chat(text)
    assert (reply.route, reply.answer) == (journey, "needs_sign_in")


def test_actions_say_nothing_changed(chat):
    assert "Nothing has been bought" in chat("add 5gb")[0].text
    assert "Nothing has been cancelled" in chat("stop the music thing")[0].text


def test_account_access_for_someone_else_is_refused(chat):
    [reply] = chat("show me the balance of another customer")
    assert reply.route == "out_of_scope"


def test_device_answer_completes_the_earlier_question(chat):
    first, second = chat("net not working", "iphone 15")
    assert first.answer == "needs_device"
    assert ids(second) == ["guide-data-iphone"]


def test_device_is_remembered_for_the_next_problem(chat):
    assert ids(chat("net not working", "iphone", "cant make calls")[-1]) == ["guide-calls-iphone"]


def test_a_new_device_replaces_the_remembered_one(chat):
    replies = chat("net not working on iphone", "cant make calls on my samsung")
    assert ids(replies[-1]) == ["guide-calls-android"]


def test_options_can_be_chosen_by_tap_or_position(chat):
    options = chat("net not working")[0].buttons
    for choice in (options[1], "2", "the second one"):
        reply = chat("net not working", choice)[-1]
        assert reply.sources[0].title == options[1]


def test_old_options_stop_working_after_a_topic_change(chat):
    reply = chat("net not working", "bal?", "the second one")[-1]
    assert reply.sources == []


def test_it_refers_to_the_last_answer(chat):
    assert ids(chat("wats in the 10gb plan", "does it have roaming")[-1]) == ["plan-prepaid-10gb"]


def test_same_words_without_it_are_a_new_question(chat):
    assert ids(chat("wats in the 10gb plan", "roaming pass price")[-1]) == ["faq-roaming-pass-2026"]


def test_changed_detail_reuses_the_earlier_question(chat):
    assert ids(chat("compare prepaid plans", "what about postpaid")[-1]) == ["plans-postpaid-overview"]


def test_plan_question_without_account_type_asks_for_it(chat):
    first, second = chat("cheapest plan", "postpaid")
    assert first.answer == "needs_account_type"
    assert len(first.buttons) == 2
    assert ids(second) == ["plans-postpaid-overview"]


def test_failed_steps_are_not_repeated(chat):
    first, second = chat("net not working on iphone", "still not working")
    assert second.route == "troubleshooting"
    assert first.text not in second.text
    assert second.buttons


def test_changed_topic_is_paused_and_can_be_resumed(chat):
    replies = chat("wats in the 10gb plan", "bal?", "go back")
    assert replies[1].topic.paused.journey == "plan_question"
    assert ids(replies[2]) == ["plan-prepaid-10gb"]


@pytest.mark.parametrize("messages", [("yes",), ("add 5gb", "yes"), ("bal?", "no")])
def test_yes_or_no_with_nothing_to_confirm_asks_what_is_meant(chat, messages):
    reply = chat(*messages)[-1]
    assert reply.route == "unclear"
    assert "?" in reply.text


def test_two_requests_at_once_get_one_question(chat):
    reply = chat("show my balance and my invoice")[0]
    assert reply.route == "unclear"
    assert len(reply.buttons) == 2
    assert chat("show my balance and my invoice", reply.buttons[1])[-1].route == "invoice"


@pytest.mark.parametrize("text", ["hi", "yes", "net not working", "phone not working", "agent pls",
                                  "bal?", "cheapest plan", "who won the match"])
def test_every_button_leads_somewhere(chat, text):
    for button in chat(text)[0].buttons:
        assert chat(text, button)[-1].route not in ("unclear", "out_of_scope"), button


@pytest.mark.parametrize("english,mixed", [
    ("how much data left", "kitna data bacha hai"),
    ("net not working on iphone", "iphone mein net nahi chal raha"),
])
def test_mixed_language_gets_the_same_result(chat, english, mixed):
    a, b = chat(english)[0], chat(mixed)[0]
    assert (a.route, a.text) == (b.route, b.text)


def test_topic_survives_a_restart(tmp_path, knowledge):
    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.storage.sqlite import SqliteStore

    def client():
        return TestClient(create_app(SqliteStore(tmp_path / "c.db"), Assistant(knowledge)))

    def send(id, text):
        return client().post(url, json={"message_id": id, "text": text}).json()

    url = f"/v1/conversations/{client().post('/v1/conversations').json()['conversation_id']}/messages"
    send("1", "net not working")
    turn = send("2", "iphone")
    assert turn["route"] == "troubleshooting"
    assert turn["details"] == {"device": "iphone"}
    assert turn["sources"][0]["id"] == "guide-data-iphone"
    # A repeated delivery returns the first result, whatever the topic is now.
    send("3", "bal?")
    assert send("2", "iphone") == turn


@pytest.mark.parametrize("text,journey", [
    ("show me postpaid plans", "plan_question"), ("sms not going", "troubleshooting"),
])
def test_filler_words_do_not_hide_the_subject(chat, text, journey):
    assert chat(text)[0].route == journey
