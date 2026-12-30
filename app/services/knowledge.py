from collections.abc import Callable
from datetime import date

from app.engine.conversation import Reply
from app.services.search import SearchIndex
from app.storage.base import Source
from app.storage.releases import Document, NoActiveRelease, ReleaseStore
from app.text import find_details

NO_SOURCE = (
    "I don't have approved information on that. "
    "I can help with plans, policies and common phone problems."
)
NEEDS_DEVICE = "The steps depend on your phone. Which one do you have?"
NEEDS_ACCOUNT_TYPE = "That depends on your account. Are you on prepaid or postpaid?"
CONFLICT = (
    "Our approved sources disagree on this, so I can't give you a firm answer. "
    "Please check with our support team before relying on either one."
)


class KnowledgeReply(Reply):
    kind: str | None = None
    source_topic: str | None = None


class KnowledgeService:
    """Answers with approved text exactly as written, so prices, codes and
    links cannot be altered."""

    def __init__(self, releases: ReleaseStore, today: Callable[[], date] = date.today):
        self._releases = releases
        self._today = today
        self._cached: tuple[str, SearchIndex] | None = None

    def answer(
        self, text: str, device: str | None = None, account_type: str | None = None
    ) -> KnowledgeReply:
        """Answer a question. `device` and `account_type` are already known. The
        account type only settles ties, so customers can ask about the other."""
        details = {"device": device, **find_details(text)}
        allowed = self._filter(details)
        index = self._index()
        best = index.tied_for_best(text, allowed)
        if not best:
            return KnowledgeReply(text=NO_SOURCE, answer="no_source")
        if {"prepaid", "postpaid"} <= {d.account_type for d in best}:
            choices = [
                next(d for d in best if d.account_type == t) for t in ("prepaid", "postpaid")
            ]
            if account_type:
                [own] = [d for d in choices if d.account_type == account_type]
                details["account_type"] = account_type
                return self._reply(own, index.on_topic(own.topic, allowed), details)
            return KnowledgeReply(
                text=NEEDS_ACCOUNT_TYPE, answer="needs_account_type",
                buttons=[d.title for d in choices], kind=best[0].kind,
            )
        # Taken from the whole index, so a conflict cannot hide below the cut-off.
        return self._reply(best[0], index.on_topic(best[0].topic, allowed), details)

    def about(self, topic: str, details: dict[str, str | None]) -> KnowledgeReply:
        """Answer again from a topic already under discussion."""
        documents = self._index().on_topic(topic, self._filter(details))
        if not documents:
            return KnowledgeReply(text=NO_SOURCE, answer="no_source")
        return self._reply(documents[0], documents, details)

    def mentions(self, topic: str, text: str) -> bool:
        return self._index().mentions(topic, text)

    def _filter(self, details: dict[str, str | None]) -> Callable[[Document], bool]:
        day = self._today()
        device, account_type = details.get("device"), details.get("account_type")
        return lambda document: (
            document.in_force(day)
            and (not device or document.device in ("any", device))
            and (not account_type or document.account_type in ("any", account_type))
        )

    def _reply(
        self, best: Document, same_topic: list[Document], details: dict[str, str | None]
    ) -> KnowledgeReply:
        about = {"kind": best.kind, "source_topic": best.topic}
        if best.device != "any" and not details.get("device"):
            return KnowledgeReply(
                text=NEEDS_DEVICE, answer="needs_device",
                buttons=[d.title for d in same_topic], **about,
            )
        rivals = [d for d in same_topic if _overlap(d, best)]
        if any(d.body != best.body for d in rivals):
            return KnowledgeReply(
                text=CONFLICT, answer="conflict", sources=[_source(d) for d in rivals], **about
            )
        body = best.body
        if best.account_type != "any" and not details.get("account_type"):
            body += f"\n\nThis applies to {best.account_type} customers."
        return KnowledgeReply(text=body, answer="answered", sources=[_source(best)], **about)

    def _index(self) -> SearchIndex:
        # The pointer is read every time, so a rollback applies at once.
        release_id = self._releases.active_id()
        if release_id is None:
            raise NoActiveRelease
        cached = self._cached
        if cached is None or cached[0] != release_id:
            cached = (release_id, SearchIndex(self._releases.get(release_id).documents))
            self._cached = cached
        return cached[1]


def _overlap(a: Document, b: Document) -> bool:
    return a.device == b.device and (
        a.account_type == b.account_type or "any" in (a.account_type, b.account_type)
    )


def _source(document: Document) -> Source:
    return Source(**document.model_dump(include={"id", "version", "title", "link"}))
