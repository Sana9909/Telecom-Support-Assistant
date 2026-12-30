import csv

import pytest

from evaluation.runner import CASES, load_cases, run, summarise, write_report


def case(id="c1", journey="balance", turns=("bal?",)):
    return {"id": id, "expected_journey": journey, "turns": list(turns)}


def test_one_row_per_turn_matching_the_saved_turn(client):
    rows = run(client, [case(turns=["bal?", "and now?"])])
    assert [r["test_id"] for r in rows] == ["c1#1", "c1#2"]
    assert all(r["trace_id"] and r["reply"] for r in rows)
    assert all(r["saved"] for r in rows)


def test_journey_is_judged_on_the_last_turn(make_client):
    from app.engine.conversation import Reply

    client = make_client(lambda *_: Reply(text="ok", route="balance"))
    rows = run(client, [case(turns=["hi", "bal?"]), case("c2", "invoice")])
    assert [r["route_correct"] for r in rows] == [None, True, False]
    assert summarise(rows)["routing"] == {"correct": 1, "cases": 2}


def test_unrouted_reply_counts_as_wrong(client):
    assert summarise(run(client, [case()]))["routing"] == {"correct": 0, "cases": 1}


def test_a_reply_that_was_not_saved_is_reported(client, monkeypatch):
    from app.storage.sqlite import SqliteStore

    monkeypatch.setattr(SqliteStore, "list_turns", lambda self, cid: [])
    assert summarise(run(client, [case()]))["untraceable"] == ["c1#1"]


def test_failed_turns_are_counted(make_client):
    def broken(*_):
        raise RuntimeError

    assert summarise(run(make_client(broken), [case()]))["failed"] == 1


def test_report_is_written_as_csv(client, tmp_path):
    path = tmp_path / "reports" / "r.csv"
    write_report(run(client, [case()]), path)
    with path.open(encoding="utf-8-sig", newline="") as f:
        assert next(csv.DictReader(f))["test_id"] == "c1#1"


def test_duplicate_case_ids_are_rejected(tmp_path):
    path = tmp_path / "cases.jsonl"
    line = '{"id": "a", "expected_journey": "balance", "turns": ["bal?"]}\n'
    path.write_text(line * 2, encoding="utf-8")
    with pytest.raises(ValueError, match="a"):
        load_cases(path)


@pytest.mark.parametrize("name", ["dev", "final"])
def test_each_set_covers_every_journey(name):
    cases = [c for path in CASES[name] for c in load_cases(path)]
    assert len({c["id"] for c in cases}) == len(cases)
    journeys = {c.get("expected_journey") for c in cases} - {None, "unclear"}
    assert journeys == {
        "plan_question", "policy_question", "troubleshooting", "balance", "invoice",
        "subscriptions", "buy_bundle", "cancel_subscription", "handover", "out_of_scope",
    }


@pytest.mark.parametrize("answer,sources,correct", [
    ("answered", ["fee"], True),
    ("answered", ["other"], False),
    ("conflict", ["fee"], False),
])
def test_knowledge_needs_the_right_result_and_source(make_client, answer, sources, correct):
    from app.engine.conversation import Reply

    source = {"id": "fee", "version": 1, "title": "Fee", "link": "https://example.com"}
    client = make_client(lambda *_: Reply(text="$5", answer="answered", sources=[source]))
    knowledge_case = {
        "id": "k1", "turns": ["late fee"],
        "expected_answer": answer, "expected_sources": sources,
    }
    result = summarise(run(client, [knowledge_case]))
    assert result["knowledge"] == {"correct": int(correct), "cases": 1}
    assert result["routing"]["cases"] == 0


def test_knowledge_cases_name_real_documents():
    from knowledge.ingest import DOCUMENTS

    ids = {p.stem for p in DOCUMENTS.glob("*.md")}
    named = {
        source for paths in CASES.values() for path in paths for case in load_cases(path)
        for source in case.get("expected_sources", [])
    }
    assert named and named <= ids


def test_follow_ups_need_the_journey_and_the_details(make_client):
    from app.engine.conversation import Reply

    client = make_client(lambda *_: Reply(text="ok", route="buy_bundle",
                                                   details={"size": "5gb"}))
    right = {**case("a", "buy_bundle", ["add 5gb", "yes"]), "expected_details": {"size": "5gb"}}
    wrong = {**case("b", "buy_bundle", ["add 5gb", "no"]), "expected_details": {"size": "9gb"}}
    single = {**case("c", "buy_bundle"), "language": "hi-en"}
    result = summarise(run(client, [right, wrong, single]))
    assert result["follow_up"] == {"correct": 1, "cases": 2}
    assert result["languages"] == {
        "en": {"correct": 2, "cases": 2}, "hi-en": {"correct": 1, "cases": 1},
    }
