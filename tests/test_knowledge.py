from datetime import date

import pytest

from app.main import create_app
from app.services.knowledge import KnowledgeService
from app.storage.releases import NoActiveRelease, ReleaseNotFound
from app.storage.sqlite import SqliteReleaseStore
from knowledge.ingest import publish

TODAY = date(2026, 12, 30)
DEFAULTS = {
    "version": 1, "kind": "faq", "account_type": "any", "device": "any",
    "status": "approved", "effective_from": "2026-01-01", "effective_to": "", "keywords": "",
}


@pytest.fixture
def docs(tmp_path):
    folder = tmp_path / "docs"
    folder.mkdir()
    return folder


@pytest.fixture
def releases(tmp_path):
    return SqliteReleaseStore(tmp_path / "knowledge.db")


@pytest.fixture
def write(docs):
    def _write(id, title, body, drop=(), **fields):
        meta = {
            **DEFAULTS, "id": id, "title": title, "topic": id,
            "link": f"https://example.com/{id}", **fields,
        }
        head = "\n".join(f"{k}: {v}" for k, v in meta.items() if k not in drop)
        (docs / f"{id}.md").write_text(f"---\n{head}\n---\n{body}\n", encoding="utf-8")

    return _write


@pytest.fixture
def ask(docs, releases):
    def _ask(text, today=TODAY):
        publish(releases, "tester", docs)
        return KnowledgeService(releases, today=lambda: today).answer(text)

    return _ask


@pytest.fixture
def base(write):
    write("top-up", "How to top up", "Dial *123#.", keywords="recharge add credit")
    write("voicemail", "Setting up voicemail", "Call 121.")
    write("abroad", "Calling abroad", "Calls cost $0.20 a minute.", keywords="international overseas")


# Answers

def test_answer_is_the_source_text_with_its_source(base, ask):
    reply = ask("how to call abroad")
    assert reply.answer == "answered"
    assert "Calls cost $0.20 a minute." in reply.text
    [source] = reply.sources
    assert (source.id, source.version) == ("abroad", 1)
    assert source.link == "https://example.com/abroad"


@pytest.mark.parametrize("text", ["set up voicemal", "VOICEMAIL??", "wats voicemail"])
def test_typos_and_shorthand_still_find_the_source(base, ask, text):
    assert [s.id for s in ask(text).sources] == ["voicemail"]


@pytest.mark.parametrize("text", ["who won the match yesterday", "how do i", "???", "ok"])
def test_no_source_means_no_answer(base, ask, text):
    reply = ask(text)
    assert reply.answer == "no_source"
    assert reply.sources == []


@pytest.mark.parametrize("dates", [
    {"effective_to": "2026-12-29"},
    {"effective_from": "2026-12-31"},
])
def test_documents_outside_their_dates_are_not_used(base, write, ask, dates):
    write("student", "Student discount", "10% off.", **dates)
    assert ask("student discount").answer == "no_source"


def test_first_and_last_effective_days_count(write, ask):
    write("student", "Student discount", "10% off.",
          effective_from="2026-12-01", effective_to="2026-12-30")
    assert ask("student discount").answer == "answered"
    assert ask("student discount", today=date(2026, 12, 1)).answer == "answered"


def test_stated_account_type_picks_the_matching_document(write, ask):
    write("fee-pre", "Late fee", "No fee.", account_type="prepaid")
    write("fee-post", "Late fee", "Fee is $5.", account_type="postpaid")
    assert [s.id for s in ask("late fee postpaid").sources] == ["fee-post"]
    assert [s.id for s in ask("late fee prepaid").sources] == ["fee-pre"]


def test_account_limits_are_stated_when_the_type_is_unknown(write, ask):
    write("fee-post", "Late fee", "Fee is $5.", account_type="postpaid")
    assert "postpaid" in ask("late fee").text


def test_a_passing_mention_is_not_an_answer(base, write, ask):
    write("late", "Late payment", "Your line stays off until the balance is paid.")
    assert ask("bal?").answer == "no_source"


def test_a_different_product_is_not_treated_as_a_typo(base, write, ask):
    write("sim", "SIM not detected", "Restart.")
    assert ask("esim").answer == "no_source"


@pytest.mark.parametrize("text", ["voicemail since morning", "voicemail very slo at nite"])
def test_when_it_happened_does_not_hide_the_topic(base, ask, text):
    assert [s.id for s in ask(text).sources] == ["voicemail"]


# Conflicts

def test_unsettled_conflict_is_admitted_without_picking_a_side(write, ask):
    write("sim-a", "SIM replacement", "It is free.", topic="sim")
    write("sim-b", "SIM replacement", "It costs $5.", topic="sim")
    reply = ask("sim replacement")
    assert reply.answer == "conflict"
    assert {s.id for s in reply.sources} == {"sim-a", "sim-b"}
    assert "free" not in reply.text and "$5" not in reply.text


def test_conflict_is_settled_by_the_document_in_force(write, ask):
    write("sim-a", "SIM replacement", "It is free.", topic="sim")
    write("sim-b", "SIM replacement", "It costs $5.", topic="sim", effective_from="2027-03-01")
    assert [s.id for s in ask("sim replacement").sources] == ["sim-a"]


def test_conflict_is_found_even_if_the_other_document_is_worded_differently(write, ask):
    write("sim-a", "SIM replacement", "It is free.", topic="sim")
    write("sim-b", "Card charges", "New cards cost $5.", topic="sim")
    assert ask("sim replacement").answer == "conflict"


# Devices

@pytest.fixture
def guides(write):
    write("data-ios", "Mobile data not working on iPhone", "Open Settings > Mobile.",
          kind="guide", topic="data", device="iphone", keywords="internet")
    write("data-android", "Mobile data not working on Android", "Open Network.",
          kind="guide", topic="data", device="android", keywords="internet")


def test_unknown_device_is_asked_for(guides, ask):
    reply = ask("net not working")
    assert reply.answer == "needs_device"
    assert "Open" not in reply.text
    assert len(reply.buttons) == 2


def test_each_device_button_leads_to_its_guide(guides, ask):
    found = [ask(button).sources[0].id for button in ask("net not working").buttons]
    assert sorted(found) == ["data-android", "data-ios"]


@pytest.mark.parametrize("text,expected", [
    ("net not working on my iphone 15", "data-ios"),
    ("net not working samsung", "data-android"),
])
def test_known_device_gets_its_own_steps(guides, ask, text, expected):
    assert [s.id for s in ask(text).sources] == [expected]


# Releases

@pytest.mark.parametrize("change,reason", [
    ({"drop": ("link",)}, "link"),
    ({"drop": ("effective_from",)}, "effective_from"),
    ({"body": "Price: TBC"}, "TBC"),
    ({"body": ""}, "body"),
    ({"link": "javascript:alert(1)"}, "link"),
    ({"status": "draft"}, "approved"),
])
def test_unfit_documents_are_left_out_with_a_reason(base, write, docs, releases, change, reason):
    write("bad", "Bad", **{"body": "Text.", **change})
    release = publish(releases, "tester", docs)
    assert "bad" not in [d.id for d in release.documents]
    [skipped] = release.skipped
    assert skipped.file == "bad.md"
    assert reason in skipped.reason


def test_publishing_nothing_usable_keeps_the_old_release(base, docs, releases):
    first = publish(releases, "tester", docs)
    for path in docs.iterdir():
        path.unlink()
    with pytest.raises(ValueError):
        publish(releases, "tester", docs)
    assert releases.active_id() == first.release_id


def test_duplicate_document_ids_stop_the_release(base, docs, releases):
    (docs / "copy.md").write_text((docs / "top-up.md").read_text(), encoding="utf-8")
    with pytest.raises(ValueError, match="top-up"):
        publish(releases, "tester", docs)


def test_rollback_restores_the_earlier_answer_without_a_restart(write, docs, releases):
    service = KnowledgeService(releases, today=lambda: TODAY)
    write("fee", "Late fee", "Fee is $5.")
    first = publish(releases, "tester", docs)
    write("fee", "Late fee", "Fee is $9.", version=2)
    publish(releases, "tester", docs)
    assert "$9" in service.answer("late fee").text
    releases.activate(first.release_id)
    reply = service.answer("late fee")
    assert "$5" in reply.text
    assert reply.sources[0].version == 1


@pytest.mark.parametrize("release_id", ["missing", "../releases/missing"])
def test_unknown_release_cannot_be_activated(base, docs, releases, release_id):
    first = publish(releases, "tester", docs)
    with pytest.raises(ReleaseNotFound):
        releases.activate(release_id)
    assert releases.active_id() == first.release_id


def test_no_release_is_an_error_not_an_empty_answer(releases):
    with pytest.raises(NoActiveRelease):
        KnowledgeService(releases).answer("late fee")


# API

@pytest.fixture
def api(tmp_path, releases, docs):
    from fastapi.testclient import TestClient

    from app.storage.sqlite import SqliteStore

    def build(admin_token="secret"):
        return TestClient(create_app(
            SqliteStore(tmp_path / "chat.db"), releases=releases,
            admin_token=admin_token, documents=docs,
        ))

    return build


ADMIN = {"Authorization": "Bearer secret"}
URL = "/v1/knowledge/releases"


def test_sources_are_saved_with_the_turn(base, docs, releases, api):
    publish(releases, "tester", docs)
    client = api()
    url = f"/v1/conversations/{client.post('/v1/conversations').json()['conversation_id']}"
    turn = client.post(f"{url}/messages", json={"message_id": "1", "text": "voicemail"}).json()
    assert turn["sources"][0]["id"] == "voicemail"
    assert client.get(url).json()["turns"] == [turn]


def test_admin_can_publish_then_roll_back(base, write, docs, releases, api):
    client = api()
    body = {"action": "publish", "approver": "Asha"}
    first = client.post(URL, json=body, headers=ADMIN).json()
    write("fee", "Late fee", "Fee is $5.")
    second = client.post(URL, json=body, headers=ADMIN).json()
    assert second["documents"] == first["documents"] + 1
    assert releases.active_id() == second["release_id"]
    back = {"action": "rollback", "release_id": first["release_id"]}
    assert client.post(URL, json=back, headers=ADMIN).status_code == 200
    assert releases.active_id() == first["release_id"]


def test_rollback_to_an_unknown_release_is_not_found(api):
    body = {"action": "rollback", "release_id": "missing"}
    response = api().post(URL, json=body, headers=ADMIN)
    assert response.status_code == 404
    assert response.json() == {"detail": "Release not found"}


@pytest.mark.parametrize("token,headers", [
    ("secret", {}),
    ("secret", {"Authorization": "Bearer wrong"}),
    ("", {"Authorization": "Bearer "}),
    (None, ADMIN),
])
def test_only_an_admin_can_release(base, releases, api, token, headers):
    body = {"action": "publish", "approver": "x"}
    assert api(token).post(URL, json=body, headers=headers).status_code == 403
    assert releases.active_id() is None


# The shipped documents

def test_shipped_documents_contain_the_planted_cases(releases):
    release = publish(releases, "tester")
    everything = release.documents
    assert len(release.skipped) == 3
    assert sum(d.kind == "guide" for d in everything) == 10
    assert len(everything) + len(release.skipped) == 50
    expired = [d for d in everything if d.effective_to and d.effective_to < TODAY]
    assert len(expired) == 3
    topics = [(d.topic, d.device) for d in everything]
    assert len({t for t in topics if topics.count(t) > 1}) == 3
