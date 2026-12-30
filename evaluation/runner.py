"""Replay test cases through the API and write one row per turn.

Run with: python -m evaluation.runner [--final]

Use --final only to report results. Never tune against the final set.
"""

import argparse
import csv
import json
import logging
import sys
import uuid
from datetime import date, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
CASES = {
    "dev": [HERE / f for f in ("cases.jsonl", "routing_dev.jsonl", "knowledge_dev.jsonl")],
    "final": [HERE / f for f in ("routing_final.jsonl", "knowledge_final.jsonl")],
}
# Fixed, so documents that expire later do not change the results.
EVALUATION_DATE = date(2026, 12, 30)
FIELDS = [
    "test_id", "message", "expected_journey", "actual_route", "route_correct",
    "expected_answer", "actual_answer", "expected_sources", "actual_sources", "answer_correct",
    "expected_details", "actual_details", "follow_up_correct", "language",
    "reply", "buttons", "latency_ms", "outcome", "trace_id", "saved",
]


def load_cases(path: Path) -> list[dict]:
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    cases = [json.loads(line) for line in lines if line.strip()]
    seen = set()
    for case in cases:
        if case["id"] in seen:
            raise ValueError(f"Duplicate case ID: {case['id']}")
        seen.add(case["id"])
    return cases


def run(client, cases: list[dict]) -> list[dict]:
    return [row for case in cases for row in _run_case(client, case)]


def _run_case(client, case: dict) -> list[dict]:
    created = client.post("/v1/conversations")
    created.raise_for_status()
    url = f"/v1/conversations/{created.json()['conversation_id']}"

    rows = []
    for number, text in enumerate(case["turns"], start=1):
        response = client.post(
            f"{url}/messages", json={"message_id": uuid.uuid4().hex, "text": text}
        )
        response.raise_for_status()
        turn = response.json()
        # Earlier turns only set the scene; the label describes the last one.
        labels = case if number == len(case["turns"]) else {}
        journey = labels.get("expected_journey")
        answer = labels.get("expected_answer")
        expected = labels.get("expected_sources")
        sources = [s["id"] for s in turn["sources"]]
        wanted = labels.get("expected_details", {})
        route_correct = turn["route"] == journey if journey else None
        answer_correct = (
            (turn["answer"], sorted(sources)) == (answer, sorted(expected)) if answer else None
        )
        follow_up_correct = None
        if number > 1 and journey:
            details_correct = wanted.items() <= turn["details"].items()
            follow_up_correct = route_correct and answer_correct is not False and details_correct
        rows.append({
            "test_id": f"{case['id']}#{number}",
            "message": text,
            "expected_journey": journey,
            "actual_route": turn["route"],
            "route_correct": route_correct,
            "expected_answer": answer,
            "actual_answer": turn["answer"],
            "expected_sources": expected,
            "actual_sources": sources,
            "answer_correct": answer_correct,
            "expected_details": wanted,
            "actual_details": turn["details"],
            "follow_up_correct": follow_up_correct,
            "language": case.get("language", "en"),
            "reply": turn["reply"],
            "buttons": turn["buttons"],
            "latency_ms": turn["latency_ms"],
            "outcome": turn["outcome"],
            "trace_id": turn["trace_id"],
        })

    history = client.get(url)
    history.raise_for_status()
    saved = {(t["trace_id"], t["reply"]) for t in history.json()["turns"]}
    for row in rows:
        row["saved"] = (row["trace_id"], row["reply"]) in saved
    return rows


def summarise(rows: list[dict]) -> dict:
    return {
        "turns": len(rows),
        "failed": sum(r["outcome"] == "failed" for r in rows),
        "untraceable": [r["test_id"] for r in rows if not r["saved"]],
        "routing": _score(rows, "route_correct"),
        "follow_up": _score(rows, "follow_up_correct"),
        "knowledge": _score(rows, "answer_correct"),
        "languages": {
            language: _score([r for r in rows if r["language"] == language], "route_correct")
            for language in sorted({r["language"] for r in rows})
        },
    }


def _score(rows: list[dict], field: str) -> dict:
    judged = [r[field] for r in rows if r[field] is not None]
    return {"correct": sum(judged), "cases": len(judged)}


def write_report(rows: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # utf-8-sig so Excel shows non-English messages correctly.
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({
                k: json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v
                for k, v in row.items()
            })


def main() -> int:
    from fastapi.testclient import TestClient

    from app.engine.assistant import Assistant
    from app.main import create_app
    from app.services.knowledge import KnowledgeService
    from app.storage.sqlite import SqliteReleaseStore, SqliteStore
    from knowledge.ingest import publish

    parser = argparse.ArgumentParser(prog="evaluation.runner")
    parser.add_argument("--final", action="store_true", help="use the final cases")
    chosen = "final" if parser.parse_args().final else "dev"

    logging.disable(logging.INFO)  # keep the summary readable
    # Each run keeps its own database, so every trace ID can be looked up later.
    base = HERE / "reports" / datetime.now().strftime("%Y%m%d-%H%M%S")
    base = base.with_name(f"{base.name}-{chosen}")
    releases = SqliteReleaseStore(base.with_suffix(".knowledge.db"))
    publish(releases, "evaluation runner")
    client = TestClient(create_app(
        SqliteStore(base.with_suffix(".db")),
        Assistant(KnowledgeService(releases, today=lambda: EVALUATION_DATE)),
        releases,
    ))
    rows = run(client, [case for path in CASES[chosen] for case in load_cases(path)])
    write_report(rows, base.with_suffix(".csv"))

    result = summarise(rows)
    print(f"Turns: {result['turns']}  Failed: {result['failed']}")
    print(f"Untraceable: {result['untraceable'] or 'none'}")
    scores = {
        "Routing": result["routing"], "Follow-ups": result["follow_up"],
        "Knowledge": result["knowledge"],
        **{f"Routing, {name}": score for name, score in result["languages"].items()},
    }
    for name, score in scores.items():
        share = score["correct"] / score["cases"] if score["cases"] else 0
        print(f"{name} ({chosen}): {score['correct']}/{score['cases']} ({share:.0%})")
    for row in rows:
        if False in (row["route_correct"], row["answer_correct"], row["follow_up_correct"]):
            print(f"  {row['test_id']} {row['message']!r}: wanted {row['expected_journey']} "
                  f"{row['expected_answer']} {row['expected_sources']} {row['expected_details']}, "
                  f"got {row['actual_route']} {row['actual_answer']} {row['actual_sources']} "
                  f"{row['actual_details']}")
    print(f"Report: {base.with_suffix('.csv')}")
    return 1 if result["failed"] or result["untraceable"] else 0


if __name__ == "__main__":
    sys.exit(main())
