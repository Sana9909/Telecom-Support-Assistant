import logging
from concurrent.futures import ThreadPoolExecutor

import pytest


def send(client, conversation_id, text="bal?", message_id="m1"):
    return client.post(
        f"/v1/conversations/{conversation_id}/messages",
        json={"message_id": message_id, "text": text},
    )


def history(client, conversation_id):
    return client.get(f"/v1/conversations/{conversation_id}").json()["turns"]


def broken_responder(text, topic, customer):
    raise RuntimeError("model down")


def test_each_conversation_gets_its_own_id(client):
    first = client.post("/v1/conversations")
    second = client.post("/v1/conversations")
    assert first.status_code == 201
    assert first.json()["conversation_id"] != second.json()["conversation_id"]


def test_message_gets_a_saved_traceable_reply(client, conversation_id):
    response = send(client, conversation_id)
    turn = response.json()
    assert response.status_code == 200
    assert turn["reply"]
    assert turn["outcome"] == "replied"
    assert turn["latency_ms"] >= 0
    assert turn["trace_id"] == response.headers["X-Trace-Id"]
    assert history(client, conversation_id) == [turn]


def test_history_survives_a_restart(client, conversation_id, make_client):
    turn = send(client, conversation_id).json()
    assert history(make_client(), conversation_id) == [turn]


def test_history_is_in_the_order_sent(client, conversation_id):
    for n in range(3):
        send(client, conversation_id, f"text {n}", f"m{n}")
    texts = [t["text"] for t in history(client, conversation_id)]
    assert texts == ["text 0", "text 1", "text 2"]


def test_duplicate_delivery_returns_the_first_turn(client, conversation_id):
    first = send(client, conversation_id).json()
    second = send(client, conversation_id).json()
    assert second == first
    assert len(history(client, conversation_id)) == 1


def test_simultaneous_duplicates_save_one_turn(client, conversation_id):
    with ThreadPoolExecutor(8) as pool:
        replies = list(pool.map(lambda _: send(client, conversation_id).json(), range(8)))
    assert all(r == replies[0] for r in replies)
    assert len(history(client, conversation_id)) == 1


def test_reusing_a_message_id_for_other_text_is_rejected(client, conversation_id):
    send(client, conversation_id, "bal?")
    assert send(client, conversation_id, "agent pls").status_code == 409


def test_same_message_id_is_allowed_in_another_conversation(client, conversation_id):
    other = client.post("/v1/conversations").json()["conversation_id"]
    send(client, conversation_id, "bal?")
    assert send(client, other, "agent pls").status_code == 200


def test_failure_is_saved_with_a_safe_reply(make_client):
    client = make_client(broken_responder)
    cid = client.post("/v1/conversations").json()["conversation_id"]
    turn = send(client, cid).json()
    assert turn["outcome"] == "failed"
    assert turn["reply"]
    assert "model down" not in turn["reply"]
    assert history(client, cid) == [turn]


@pytest.mark.parametrize("text", ["", "   ", "x" * 2001])
def test_unusable_text_is_rejected(client, conversation_id, text):
    assert send(client, conversation_id, text).status_code == 422
    assert history(client, conversation_id) == []


def test_unknown_conversation_is_not_found(client):
    assert send(client, "missing").json() == {"detail": "Conversation not found"}
    assert client.get("/v1/conversations/missing").json() == {"detail": "Conversation not found"}


def test_log_has_the_trace_id_but_not_the_message(client, conversation_id, caplog):
    with caplog.at_level(logging.INFO, logger="app"):
        turn = send(client, conversation_id, "my number is 5550100").json()
    assert turn["trace_id"] in caplog.text
    assert "5550100" not in caplog.text


def test_failure_log_does_not_leak_the_message(make_client, caplog):
    def leaky(text, topic, customer):
        raise ValueError(f"cannot parse {text}")

    client = make_client(leaky)
    cid = client.post("/v1/conversations").json()["conversation_id"]
    turn = send(client, cid, "my number is 5550100").json()
    assert turn["trace_id"] in caplog.text
    assert "ValueError" in caplog.text
    assert "5550100" not in caplog.text


def test_chat_page_is_served(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
