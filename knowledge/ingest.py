"""Turn approved documents into a release and make it the active one.

Run with:
  python -m knowledge.ingest publish --approver NAME
  python -m knowledge.ingest list
  python -m knowledge.ingest rollback RELEASE_ID
"""

import argparse
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from pydantic import ValidationError

from app.storage.releases import Document, Release, ReleaseNotFound, ReleaseStore, Skipped

DOCUMENTS = Path(__file__).resolve().parent / "documents"
UNFINISHED = re.compile(r"\b(TBC|TBD|TODO)\b")


class Unfit(Exception):
    pass


def parse(text: str) -> Document:
    """Read a file with a `key: value` header between two --- lines."""
    parts = re.split(r"^---\s*$", text, maxsplit=2, flags=re.MULTILINE)
    if len(parts) != 3 or parts[0].strip():
        raise Unfit("header missing")
    fields = {}
    for line in parts[1].strip().splitlines():
        key, colon, value = line.partition(":")
        if not colon:
            raise Unfit(f"header line has no colon: {line}")
        if value.strip():
            fields[key.strip()] = value.strip()
    try:
        document = Document(**fields, body=parts[2])
    except ValidationError as error:
        raise Unfit("; ".join(f"{e['loc'][0]}: {e['msg']}" for e in error.errors()))
    if document.status != "approved":
        raise Unfit("not approved")
    if mark := UNFINISHED.search(document.body):
        raise Unfit(f"unfinished text: {mark.group()}")
    return document


def build(approver: str, folder: Path) -> Release:
    documents, skipped = [], []
    for path in sorted(folder.glob("*.md")):
        try:
            document = parse(path.read_text(encoding="utf-8"))
        except Unfit as error:
            skipped.append(Skipped(file=path.name, reason=str(error)))
            continue
        if any(d.id == document.id for d in documents):
            raise ValueError(f"Two documents use the ID {document.id}")
        documents.append(document)
    if not documents:
        raise ValueError("No usable documents to publish")
    now = datetime.now(timezone.utc)
    return Release(
        release_id=f"{now:%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}",
        created_at=now.isoformat(),
        approver=approver,
        documents=documents,
        skipped=skipped,
    )


def publish(store: ReleaseStore, approver: str, folder: Path | None = None) -> Release:
    release = build(approver, folder or DOCUMENTS)
    store.save(release)
    store.activate(release.release_id)
    return release


def main() -> None:
    from app.main import default_release_store

    parser = argparse.ArgumentParser(prog="knowledge.ingest")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("publish").add_argument("--approver", required=True)
    commands.add_parser("list")
    commands.add_parser("rollback").add_argument("release_id")
    args = parser.parse_args()
    store = default_release_store()

    if args.command == "publish":
        release = publish(store, args.approver)
        print(f"Published {release.release_id} with {len(release.documents)} documents")
        for item in release.skipped:
            print(f"  Skipped {item.file}: {item.reason}")
    elif args.command == "rollback":
        try:
            store.activate(args.release_id)
        except ReleaseNotFound:
            parser.error(f"no release {args.release_id}")
        print(f"Active release is now {args.release_id}")
    else:
        active = store.active_id()
        for release_id in store.list_ids():
            print(release_id, "(active)" if release_id == active else "")


if __name__ == "__main__":
    main()
